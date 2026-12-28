// Startup request budget for the shared Vue app.
//
// Boots the real application (Vite dev server, real router and App.vue) in
// Chromium against a fixture backend that answers every /api request after a
// fixed latency, then checks which bootstrap reads startup issues, how many
// of them are serial before the shell is usable, and when optional
// maintenance runs. STARTUP_REQUEST_REPORT=1 prints the request table.
import assert from 'node:assert/strict'
import test, { describe } from 'node:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import { chromium } from '@playwright/test'
import viteConfig from '../vite.config.js'

const root = fileURLToPath(new URL('..', import.meta.url))
const LATENCY_MS = 60
// Maintenance answers more slowly than the queue's gap between tasks, so a
// task that resolved before its network work finished would overlap the next.
const SLOW = { '/api/collections/7': 800, '/api/collections/8': Infinity, '/api/headless/status': 1500, '/api/stimpack-marketplace/sync': 400 }
const DESKTOP_CHECK_MS = 800
const MAINTENANCE = ['/api/stimpack-marketplace/sync', '/api/headless/status']
const BUNDLE = 'ai.stimma.stimma.debug'

function profile(id, extra = {}) {
  return { id, name: id, database: `${id}.db`, db_guid: `guid-${id}`, has_pin: false, pin_idle_timeout_minutes: 30, ...extra }
}

const settingsBody = { bundle_id: BUNDLE, sandbox: 'default', theme: 'dark', developer_mode: false, tool_providers: [], wildcards: [], prompt_segments: [],
  readiness: { ready: true, has_agent_llm: true, has_generation: true, missing: [], wizard_version: 1, wizard_seen_version: 1 } }

const fixed = {
  '/api/models/available': { models: [{ slug: 'auto', name: 'Auto', source: 'auto', available: true, status: 'available', resolved_slug: 'fixture:model' }], llm_configured: true, default: 'auto', role_defaults: {} },
  '/api/processing/stats': { phase_stats: {} },
  '/api/processing/status': {},
  '/api/auth/status': { authenticated: false },
  '/api/feature-flags': {},
  '/api/stimpack-marketplace/sync': { installed: [], updated: [], changed: false },
  '/api/telemetry/track': {},
}

// Each case owns its browser context and fixture backend. Share the Vite
// server, while overlapping independent startup/maintenance waits.
describe('startup request budget', { concurrency: 3 }, () => {
let server
let browser
test.before(async () => {
  const config = viteConfig()
  delete config.server.proxy
  const cacheDir = mkdtempSync(join(tmpdir(), 'startup-bootstrap-vite-'))
  // Builds with an update endpoint run the desktop update loop.
  config.define = { ...config.define, 'import.meta.env.VITE_STIMMA_UPDATE_ENDPOINT': JSON.stringify('https://updates.invalid') }
  server = await createServer({ ...config, configFile: false, root, cacheDir, logLevel: 'error',
    server: { port: 0, host: '127.0.0.1', strictPort: false, hmr: false, watch: null } })
  await server.listen()
  browser = await chromium.launch()
  // Warm the dependency optimizer so the first measured boot is not a cold transform.
  const page = await browser.newPage()
  await page.route(/\/api\//, route => route.fulfill({ contentType: 'application/json', body: '[]' }))
  await page.goto(`${server.resolvedUrls.local[0]}home`).catch(() => {})
  await page.waitForTimeout(3000)
  await page.close()
  test.after(() => rmSync(cacheDir, { recursive: true, force: true }))
})
test.after(async () => {
  await browser?.close()
  await server?.close()
})

/**
 * Boot the app. `backend.profiles` is the roster; `backend.pins` maps profile
 * id -> PIN the fixture enforces on profile-scoped routes like the server's
 * middleware does.
 */
async function boot(t, { profiles = [profile('main')], pins = {}, storedProfile = 'main', cachedPin = null, desktop = false, desktopConnectionState = 'ready', profilesStatus = 200, path = 'home', savedRoute = null, savedRoutes = null, stallFlows = false, holdSettings = false, installClock = false, viewport = { width: 1280, height: 860 }, collection7ProjectId = null, preferences = {}, holdUpdaterLoop = false } = {}) {
  const context = await browser.newContext({ viewport })
  t.after(() => context.close())
  const page = await context.newPage()
  if (installClock) await page.clock.setFixedTime(new Date('2026-01-01T00:00:00Z'))
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  let markProjectsArrived
  const projectsArrived = new Promise(resolve => { markProjectsArrived = resolve })
  const backend = { profiles, pins, profilesStatus, log: [], arrived: [], projectsArrived }
  await page.addInitScript(({ bundle, storedProfile, cachedPin, savedRoute, savedRoutes }) => {
    if (sessionStorage.getItem('startup-test-seeded')) return
    sessionStorage.setItem('startup-test-seeded', '1')
    localStorage.setItem(`stimma_${bundle}_default_global_onboarding_completed`, '1')
    localStorage.setItem('stimma_install_terms_accepted', JSON.stringify({ version: 999, at: Date.now() }))
    if (storedProfile) localStorage.setItem('profileId', storedProfile)
    if (savedRoute) localStorage.setItem(`stimma_${bundle}_default_${storedProfile}_last_route`, savedRoute)
    if (savedRoutes) {
      localStorage.setItem('stimma_bundle_id', bundle)
      localStorage.setItem('stimma_sandbox', 'default')
      for (const [id, route] of Object.entries(savedRoutes)) {
        localStorage.setItem(`stimma_${bundle}_default_${id}_last_route`, route)
      }
    }
    if (cachedPin) {
      const pinKey = savedRoutes ? `stimma_${bundle}_default_global_pin_cache` : 'stimma_global_pin_cache'
      sessionStorage.setItem(pinKey, JSON.stringify({
        [cachedPin.profileId]: { pin: cachedPin.pin, lastActivity: Date.now() - (cachedPin.idleMs ?? 0), timeoutMinutes: 30 },
      }))
    }
  }, { bundle: BUNDLE, storedProfile, cachedPin, savedRoute, savedRoutes })
  if (desktop) {
    // A minimal Electron bridge: same-origin backend, one ready local device,
    // and an app update check that takes a while (recorded on the page clock).
    const port = Number(new URL(server.resolvedUrls.local[0]).port)
    await page.addInitScript(({ port, checkMs, connectionState }) => {
      window.updateChecks = []
      const calls = {
        kind: 'electron',
        getBackendPort: async () => port,
        getWindowProfile: async () => null,
        mdGetState: async () => ({ activeDeviceId: 'local', devices: [], connectionState }),
        mdOnConnectionState: () => () => {},
        mdRefreshDevices: async () => [],
        mdLocalStatus: async () => ({}),
        getAppVersion: async () => '1.0.0',
        authLocal: async () => ({ ok: true, status: 200, data: { authenticated: false } }),
        checkForUpdate: async () => {
          const check = { start: performance.now() }
          window.updateChecks.push(check)
          await new Promise(resolve => setTimeout(resolve, checkMs))
          check.end = performance.now()
          return null
        },
      }
      window.stimmaDesktop = new Proxy(calls, { get: (target, key) => (key in target ? target[key] : async () => null) })
    }, { port, checkMs: DESKTOP_CHECK_MS, connectionState: desktopConnectionState })
  }
  if (holdUpdaterLoop) {
    // Another window owns the update loop until the test releases it.
    await page.addInitScript(() => {
      void navigator.locks.request('stimma-updater-loop', () => new Promise(resolve => { window.releaseUpdaterLoop = resolve }))
    })
  }
  // Page-clock timeline: when the shell first renders, and every API request's
  // start and response end (Resource Timing), so ordering is exact.
  await page.addInitScript(() => {
    performance.setResourceTimingBufferSize(10_000)
    new MutationObserver((_, observer) => {
      if (!document.querySelector('.top-bar')) return
      window.__shellAt = performance.now()
      observer.disconnect()
    }).observe(document, { childList: true, subtree: true })
  })
  await page.routeWebSocket(/\/ws/, () => {})
  await page.route(/\/api\//, async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const profileId = request.headers()['x-profile-id'] || null
    backend.arrived.push({ method: request.method(), path, profileId })
    if (path === '/api/projects' && request.method() === 'GET' && (!backend.pins[profileId] || request.headers()['x-profile-pin'] === backend.pins[profileId])) {
      markProjectsArrived()
    }
    if (stallFlows && path === '/api/preferences/experimental_flows' && request.method() === 'GET') {
      backend.resolveFlows = () => route.fulfill({ json: { value: { enabled: false } } })
      return
    }
    if (holdSettings && path === '/api/settings' && request.method() === 'GET') {
      await new Promise(resolve => { backend.resolveSettings = resolve })
    }
    if (SLOW[path] === Infinity) return // a read that never answers
    await new Promise(resolve => setTimeout(resolve, SLOW[path] ?? LATENCY_MS))
    let status = 200
    let body = []
    const exempt = path === '/api/profiles' || /^\/api\/profiles\/[^/]+\/verify-pin$/.test(path) || path.startsWith('/api/telemetry')
    const pin = backend.pins[profileId]
    if (!exempt && pin && request.headers()['x-profile-pin'] !== pin) {
      status = 403
      body = { detail: 'PIN required', requires_pin: true, profile_id: profileId }
    } else if (path === '/api/profiles') {
      if (backend.profilesStatus !== 200) {
        status = backend.profilesStatus
        body = { detail: 'Unavailable' }
      } else {
        body = { profiles: backend.profiles }
      }
    } else if (path.endsWith('/verify-pin')) {
      const id = path.split('/')[3]
      const ok = JSON.parse(request.postData() || '{}').pin === backend.pins[id]
      status = ok ? 200 : 401
      body = ok ? { valid: true } : { detail: 'Invalid PIN' }
    } else if (path === '/api/settings') {
      body = { ...settingsBody, profile_id: profileId, profiles: backend.profiles }
    } else if (path === '/api/collections/7') {
      body = { id: 7, name: 'Deep-linked collection', project_id: collection7ProjectId, items: [], sections: [] }
    } else if (path === '/api/projects' && collection7ProjectId != null) {
      body = [{ id: collection7ProjectId, name: 'Secret Project' }]
    } else if (path === '/api/headless/status') {
      status = 404
      body = {}
    } else if (path.startsWith('/api/preferences/') && preferences[path.split('/')[3]]) {
      body = { value: preferences[path.split('/')[3]] }
    } else if (fixed[path]) {
      body = fixed[path]
    }
    backend.log.push({ method: request.method(), path, profileId, status })
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) }).catch(() => {})
  })
  await page.goto(`${server.resolvedUrls.local[0]}${path}`)
  t.after(() => assert.deepEqual(errors, []))
  return { page, backend }
}

async function shellVisibleAt(page) {
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
  return page.evaluate(() => window.__shellAt)
}

async function timeline(page) {
  return page.evaluate(() => performance.getEntriesByType('resource')
    .filter(e => new URL(e.name).pathname.startsWith('/api/'))
    .map(e => ({ path: new URL(e.name).pathname, start: e.startTime, end: e.responseEnd })))
}

function count(backend, path, { method = 'GET', status } = {}) {
  return backend.log.filter(r => r.path === path && r.method === method && (status === undefined || r.status === status)).length
}

// Longest chain of requests where each starts only after the previous one
// answered, among requests that finished before `until`: the number of
// network round trips the user waited for in sequence.
function serialDepth(log, until) {
  const done = log.filter(r => r.end <= until).sort((a, b) => a.start - b.start)
  const depth = []
  done.forEach((r, i) => {
    depth[i] = 1 + Math.max(0, ...done.slice(0, i).map((q, j) => (q.end <= r.start + 1 ? depth[j] : 0)))
  })
  return Math.max(0, ...depth)
}

function report(title, entries, shellAt) {
  if (!process.env.STARTUP_REQUEST_REPORT) return
  const rows = new Map()
  for (const r of entries) {
    const key = r.path
    const row = rows.get(key) || { total: 0, beforeShell: 0, first: r.start }
    row.total++
    if (r.end <= shellAt) row.beforeShell++
    rows.set(key, row)
  }
  console.log(`\n${title}: shell at ${Math.round(shellAt)} ms, serial round trips before shell ${serialDepth(entries, shellAt)}, ${entries.length} requests`)
  console.log('| Request | Total | Before shell | First start (ms) |\n| --- | ---: | ---: | ---: |')
  for (const [key, row] of [...rows].sort((a, b) => a[1].first - b[1].first)) {
    console.log(`| ${key} | ${row.total} | ${row.beforeShell} | ${Math.round(row.first)} |`)
  }
}

// Let deferred maintenance run to completion before counting.
async function settle(page, backend, path = MAINTENANCE[0]) {
  await page.waitForFunction(() => true)
  const deadline = Date.now() + 15_000
  while (!backend.log.some(r => r.path === path) && Date.now() < deadline) await page.waitForTimeout(100)
  await page.waitForTimeout(1500)
}

test('startup reads one profile roster and one settings snapshot, two serial round trips before the shell', async t => {
  const { page, backend } = await boot(t)
  const shellAt = await shellVisibleAt(page)
  await settle(page, backend)
  const entries = await timeline(page)
  report('Startup (unlocked profile)', entries, shellAt)

  assert.equal(count(backend, '/api/profiles'), 1, 'one /profiles roster per server scope')
  assert.equal(count(backend, '/api/settings'), 1, 'one /settings snapshot per profile scope')
  assert.ok(serialDepth(entries, shellAt) <= 2, `serial round trips before the shell: ${serialDepth(entries, shellAt)}`)
})

test('optional maintenance waits for the usable shell, runs one task at a time, and still runs', async t => {
  const { page, backend } = await boot(t)
  const shellAt = await shellVisibleAt(page)
  await settle(page, backend)

  const maintenance = (await timeline(page)).filter(r => MAINTENANCE.includes(r.path))
  for (const path of MAINTENANCE) assert.ok(maintenance.some(r => r.path === path), `${path} still runs`)
  for (const r of maintenance) assert.ok(r.start >= shellAt, `${r.path} started at ${Math.round(r.start)} before the shell at ${Math.round(shellAt)}`)
  assertSequential(maintenance)
})

// Each maintenance task's network work ends before the next task's begins.
// Every request counts, not only the first per endpoint. `parallel` units
// (the desktop update check) deliberately run companion requests alongside
// themselves; those that start inside such a unit belong to it, and the unit
// as a whole must still end before the next task begins.
function assertSequential(requests, parallel = []) {
  const units = parallel.map(u => ({ ...u, ownEnd: u.end }))
  for (const r of requests) {
    // Companions start alongside the unit's own work (allow a millisecond of
    // clock skew between the bridge and Resource Timing), not after it.
    const owner = units.find(u => u.ownEnd !== undefined && r.start >= u.start - 1 && r.start <= u.ownEnd)
    if (owner) owner.end = Math.max(owner.end, r.end)
    else units.push({ ...r })
  }
  units.sort((a, b) => a.start - b.start)
  for (let i = 1; i < units.length; i++) {
    assert.ok(units[i].start >= units[i - 1].end, `${units[i].path} at ${Math.round(units[i].start)} overlapped ${units[i - 1].path} ending ${Math.round(units[i - 1].end)}`)
  }
}

test('the desktop update loop finishes its first check before the next maintenance task', async t => {
  const { page, backend } = await boot(t, { desktop: true })
  const shellAt = await shellVisibleAt(page)
  await settle(page, backend)
  const checks = await page.evaluate(() => window.updateChecks)
  assert.equal(checks.length, 1, 'the desktop update check still runs')
  assert.ok(checks[0].start >= shellAt, 'after the shell')
  const work = (await timeline(page)).filter(r => MAINTENANCE.includes(r.path))
  for (const path of MAINTENANCE) assert.ok(work.some(r => r.path === path), `${path} still runs`)
  assert.ok(work.filter(r => r.path === '/api/headless/status').length >= 2, 'the update check consults the server too')
  assertSequential(work, [{ path: 'app update check', parallel: true, ...checks[0] }])
})

test('a window that takes over the update loop after locking keeps its manual update policy', async t => {
  const { page, backend } = await boot(t, { desktop: true, holdUpdaterLoop: true,
    profiles: [profile('main', { has_pin: true })], pins: { main: '2468' }, cachedPin: { profileId: 'main', pin: '2468' },
    preferences: { app_updates_policy: { mode: 'manual' } } })
  await shellVisibleAt(page)
  await settle(page, backend)
  await page.keyboard.press('Control+Shift+L')
  await page.locator('.lock-screen-profile-dropdown').waitFor()
  await page.evaluate(() => window.releaseUpdaterLoop())
  await page.waitForTimeout(1000)
  assert.equal(await page.evaluate(() => window.updateChecks.length), 0)
})

test('a PIN-locked start sees only profile metadata, then unlock fetches its settings fresh', async t => {
  const { page, backend } = await boot(t, { profiles: [profile('main', { has_pin: true })], pins: { main: '2468' } })
  await page.locator('.lock-screen-profile-dropdown').waitFor({ timeout: 30_000 })
  await page.waitForTimeout(500)
  // Pre-unlock: the roster is the only metadata read; nothing protected was served or requested.
  assert.equal(count(backend, '/api/profiles'), 1)
  assert.equal(count(backend, '/api/settings', { status: 200 }), 0)
  assert.ok(count(backend, '/api/settings') <= 1, 'at most the early settings request, refused')
  assert.equal(count(backend, '/api/projects'), 0)
  assert.equal(await page.evaluate(async () => (await import('/src/composables/useBootstrapSnapshot.js')).peekSettingsSnapshot()), null)
  const before = count(backend, '/api/settings')
  await page.keyboard.type('2468')
  await page.keyboard.press('Enter')
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
  await page.waitForTimeout(500)
  assert.equal(count(backend, '/api/settings') - before, 1, 'unlock fetches settings once, fresh')
  assert.equal(count(backend, '/api/settings', { status: 200 }), 1)

  // Locking discards the protected snapshot: the next unlock must refetch.
  await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Shift+L' : 'Control+Shift+L')
  await page.locator('.lock-screen-profile-dropdown').waitFor({ timeout: 10_000 })
  const locked = count(backend, '/api/settings')
  await page.keyboard.type('2468')
  await page.keyboard.press('Enter')
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
  await page.waitForTimeout(500)
  assert.equal(count(backend, '/api/settings') - locked, 1, 'unlock after a lock refetches settings')
  // Unlocking still runs deferred maintenance for the profile.
  await settle(page, backend)
  assert.ok(count(backend, '/api/stimpack-marketplace/sync', { method: 'POST' }) >= 1)
})

test('a deep link whose route guard is still fetching is not replaced by the saved route', async t => {
  // Startup now finishes before the collection's owner check answers.
  const { page, backend } = await boot(t, { path: 'collections/7', savedRoute: '/browse' })
  await shellVisibleAt(page)
  await settle(page, backend)
  assert.equal(new URL(page.url()).pathname, '/collections/7')
})

test('a deep link whose guard never answers still gets the shell and keeps its destination', async t => {
  const { page, backend } = await boot(t, { path: 'collections/8', savedRoute: '/browse' })
  const shellAt = await shellVisibleAt(page)
  assert.ok(shellAt < 15_000, `shell at ${Math.round(shellAt)} ms`)
  await settle(page, backend)
  assert.equal(new URL(page.url()).pathname, '/collections/8', 'not replaced by the saved route')
})

test('opening the app at its root restores the saved route', async t => {
  const { page, backend } = await boot(t, { path: '', savedRoute: '/browse' })
  await shellVisibleAt(page)
  await settle(page, backend)
  assert.equal(new URL(page.url()).pathname, '/browse')
})

test('a profile unlocked by a cached PIN reuses the roster for its PIN policy', async t => {
  const { page, backend } = await boot(t, { profiles: [profile('main', { has_pin: true })], pins: { main: '2468' }, cachedPin: { profileId: 'main', pin: '2468' } })
  const shellAt = await shellVisibleAt(page)
  await settle(page, backend)
  assert.equal(await page.locator('.lock-screen-profile-dropdown').count(), 0)
  assert.equal(count(backend, '/api/profiles'), 1, 'lock check and idle policy share the startup roster')
  assert.equal(count(backend, '/api/settings'), 1)
  assert.equal(count(backend, '/api/settings', { status: 200 }), 1)
  assert.ok(serialDepth(await timeline(page), shellAt) <= 2)
})

test('a PIN past its deadline while timers were suspended is not satisfied from the snapshot', async t => {
  const { page, backend } = await boot(t, {
    profiles: [profile('main', { has_pin: true })], pins: { main: '2468' },
    cachedPin: { profileId: 'main', pin: '2468' },
  })
  await shellVisibleAt(page)
  const before = count(backend, '/api/settings')
  const result = await page.evaluate(async () => {
    const { useSettingsApi } = await import('/src/composables/useSettingsApi.js')
    const pinLock = await import('/src/composables/usePinLock.js')
    const { fetchSettings } = useSettingsApi()
    // A 15-second limit, a fresh unlock, and a fresh snapshot.
    pinLock.syncPinTimeouts([{ id: 'main', has_pin: true, pin_idle_timeout_minutes: 0.25 }])
    pinLock.cachePin('main', '2468')
    await fetchSettings()
    const early = (await fetchSettings({ reuse: true })).profile_id
    // The wall clock moves past the PIN deadline without delivering any timer
    // (sleep), still well inside the snapshot's own reuse window, and the very
    // next thing the page does is reuse settings.
    const realNow = Date.now
    const jumped = realNow() + 16_000
    Date.now = () => jumped
    let pending
    try {
      pending = fetchSettings({ reuse: true })
    } finally {
      Date.now = realNow
    }
    const late = await pending.then(s => s.profile_id, e => e.response?.status ?? e.message)
    return { early, late, pin: pinLock.getCachedPin('main') }
  })
  assert.deepEqual(result, { early: 'main', late: 403, pin: null }, 'past the deadline only the server may answer, and it refuses')
  assert.equal(count(backend, '/api/settings') - before, 2, 'one fresh read, then the refused one; the early reuse asked nothing')
})

test('a refusal after a successful read leaves nothing protected to reuse', async t => {
  const { page, backend } = await boot(t)
  await shellVisibleAt(page)
  await settle(page, backend)
  backend.pins.main = '1357' // e.g. a PIN set from another client
  const result = await page.evaluate(async () => {
    const { useSettingsApi } = await import('/src/composables/useSettingsApi.js')
    const { fetchSettings } = useSettingsApi()
    const status = e => e.response?.status ?? e.message
    const fresh = await fetchSettings().then(() => 'served', status)
    const reused = await fetchSettings({ reuse: true }).then(() => 'served', status)
    return { fresh, reused }
  })
  assert.deepEqual(result, { fresh: 403, reused: 403 })
})

test('profile switches, server switches, and lock events invalidate the right snapshots', async t => {
  const { page, backend } = await boot(t, { profiles: [profile('main'), profile('other')] })
  await shellVisibleAt(page)
  await settle(page, backend)
  const result = await page.evaluate(async () => {
    const snap = await import('/src/composables/useBootstrapSnapshot.js')
    const { setCurrentProfileId } = await import('/src/composables/useProfile.js')
    const { useSettingsApi } = await import('/src/composables/useSettingsApi.js')
    const { fetchSettings } = useSettingsApi()
    const out = {}
    out.reused = (await fetchSettings({ reuse: true })).profile_id
    setCurrentProfileId('other')
    out.switched = (await fetchSettings({ reuse: true })).profile_id
    setCurrentProfileId('main')
    out.back = (await fetchSettings({ reuse: true })).profile_id
    window.dispatchEvent(new CustomEvent('pin-auto-locked', { detail: { profileId: 'main' } }))
    out.afterLock = snap.peekSettingsSnapshot() === null
    await fetchSettings({ reuse: true })
    window.dispatchEvent(new Event('stimma:workspace-changing'))
    out.afterServerSwitch = snap.peekSettingsSnapshot() === null && snap.peekProfilesSnapshot() === null
    return out
  })
  assert.deepEqual(result, { reused: 'main', switched: 'other', back: 'main', afterLock: true, afterServerSwitch: true })
  const settings = backend.log.filter(r => r.path === '/api/settings').map(r => r.profileId)
  // Startup, then 'other' and 'main' again (switching away discards the old profile's snapshot), then after the lock.
  assert.deepEqual(settings, ['main', 'other', 'main', 'main'])
})


test('experimental Flows discovery cannot delay startup or overwrite a saved choice', async t => {
  const { page, backend } = await boot(t, { stallFlows: true })
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 3000 })
  const sidebar = page.locator('.navigation-sidebar')
  assert.equal(await sidebar.getByRole('button', { name: 'Flows', exact: true }).count(), 0)
  await sidebar.getByRole('button', { name: 'Settings', exact: true }).click()
  await page.getByRole('button', { name: 'Preferences', exact: true }).click()
  const toggle = page.getByRole('switch', { name: 'Enable Flows', exact: true })
  await toggle.click()
  await page.waitForFunction(() => document.querySelector('[role="switch"][aria-label="Enable Flows"]')?.getAttribute('aria-checked') === 'true')
  await backend.resolveFlows()
  await page.waitForTimeout(150)
  assert.equal(await toggle.getAttribute('aria-checked'), 'true', 'a delayed startup read cannot overwrite the saved opt-in')
})

test('transient /profiles failure at startup fails closed until retry succeeds for a PIN-protected profile', async t => {
  const { page, backend } = await boot(t, {
    profiles: [profile('main', { has_pin: true })],
    pins: { main: '2468' },
    profilesStatus: 503,
  })
  await page.locator('[data-pin-status-unknown]').waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.locator('.top-bar').count(), 0, 'must not fail open into unlocked shell')
  assert.equal(count(backend, '/api/settings', { status: 200 }), 0)
  assert.equal(count(backend, '/api/projects'), 0)

  backend.profilesStatus = 200
  await page.getByRole('button', { name: 'Retry', exact: true }).click()
  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.locator('[data-pin-status-unknown]').count(), 0)
  assert.equal(await page.locator('.top-bar').count(), 0)

  await page.keyboard.type('2468')
  await page.keyboard.press('Enter')
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
})

test('transient /profiles failure at startup fails closed and retry opens an unprotected profile', async t => {
  const { page, backend } = await boot(t, {
    profiles: [profile('main', { has_pin: false })],
    profilesStatus: 503,
  })
  await page.locator('[data-pin-status-unknown]').waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.locator('.top-bar').count(), 0)

  backend.profilesStatus = 200
  await page.getByRole('button', { name: 'Retry', exact: true }).click()
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.locator('[data-pin-status-unknown]').count(), 0)
})

test('unreachable desktop server still presents ConnectionScreen when /profiles fails', async t => {
  const { page } = await boot(t, {
    profiles: [profile('main', { has_pin: true })],
    pins: { main: '2468' },
    desktop: true,
    desktopConnectionState: 'unreachable',
    profilesStatus: 503,
  })
  await page.getByRole('button', { name: 'Choose another server', exact: true }).waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.locator('[data-pin-status-unknown]').count(), 0)
  assert.equal(await page.locator('.top-bar').count(), 0)
})

test('non-window profile switch from the lock screen reloads cleanly and preserves a protected detail route', async t => {
  const { page, backend } = await boot(t, {
    profiles: [
      profile('alpha', { name: 'Alpha', has_pin: true }),
      profile('beta', { name: 'Beta', has_pin: true }),
    ],
    pins: { alpha: '1111', beta: '2222' },
    storedProfile: 'alpha',
    savedRoutes: { alpha: '/home', beta: '/collections/7' },
    collection7ProjectId: 42,
  })
  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  await page.evaluate(() => { window.__leakedFromAlpha = true })

  await page.locator('.lock-screen-profile-dropdown button').click()
  const reloaded = page.waitForURL('**/collections/7')
  await page.locator('.lock-screen-profile-dropdown').getByText('Beta', { exact: true }).click()
  await reloaded

  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.evaluate(() => window.__leakedFromAlpha), undefined, 'page must reload to clear prior profile singletons')
  assert.equal(await page.evaluate(() => localStorage.getItem('profileId')), 'beta')
  assert.equal(await page.locator('.top-bar').count(), 0)
  assert.equal(count(backend, '/api/collections/7', { status: 403 }), 0, 'must not probe protected detail route while locked')

  await page.keyboard.type('2222')
  await page.keyboard.press('Enter')
  await page.locator('.top-bar').first().waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(new URL(page.url()).pathname, '/collections/7')
  assert.equal(count(backend, '/api/collections/7', { status: 200 }) >= 1, true)
  const routeMeta = await page.evaluate(async () => {
    const router = (await import('/src/router/index.js')).default
    return {
      workingProjectId: router.currentRoute.value.meta.workingProjectId,
      deferredWhileLocked: router.currentRoute.value.meta.deferredWhileLocked,
    }
  })
  assert.deepEqual(routeMeta, { workingProjectId: 42, deferredWhileLocked: undefined })
})

test('compact layout does not fetch protected detail routes while locked', async t => {
  const { page, backend } = await boot(t, {
    profiles: [profile('main', { has_pin: true })],
    pins: { main: '2468' },
    path: 'collections/7',
    viewport: { width: 390, height: 844 },
  })
  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  await page.waitForTimeout(200)
  assert.equal(backend.arrived.filter(r => r.path === '/api/collections/7').length, 0, 'compact tab watcher must wait for unlock')
})

test('non-window profile switch from SettingsModal reloads onto target route and preserves cached PINs', async t => {
  const { page } = await boot(t, {
    profiles: [
      profile('alpha', { name: 'Alpha', has_pin: true }),
      profile('beta', { name: 'Beta', has_pin: true }),
    ],
    pins: { alpha: '1111', beta: '2222' },
    storedProfile: 'alpha',
    cachedPin: { profileId: 'alpha', pin: '1111' },
    savedRoutes: { alpha: '/home', beta: '/browse' },
  })
  await shellVisibleAt(page)
  await page.evaluate(() => { window.__leakedFromSettings = true })

  const sidebar = page.locator('.navigation-sidebar')
  await sidebar.getByRole('button', { name: 'Settings', exact: true }).click()
  await page.getByRole('button', { name: 'Profiles', exact: true }).click()
  const reloaded = page.waitForURL('**/browse')
  await page.locator('[data-settings-content]').getByText('Beta', { exact: true }).click()
  await reloaded

  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  assert.equal(await page.evaluate(() => window.__leakedFromSettings), undefined, 'SettingsModal switch must reload cleanly')
  assert.equal(await page.evaluate(() => localStorage.getItem('profileId')), 'beta')
  const cachedPins = await page.evaluate(bundle => JSON.parse(sessionStorage.getItem(`stimma_${bundle}_default_global_pin_cache`) || '{}'), BUNDLE)
  assert.equal(cachedPins.alpha?.pin, '1111', 'cached PINs must not be cleared on profile switch')
})

test('a cached PIN that expires while startup awaits settings stays locked instead of revealing the shell', async t => {
  const { page, backend } = await boot(t, {
    profiles: [profile('main', { has_pin: true })],
    pins: { main: '2468' },
    cachedPin: { profileId: 'main', pin: '2468', idleMs: 0 },
    holdSettings: true,
    installClock: true,
  })
  t.after(() => backend.resolveSettings?.())
  // /api/projects is prefetched only after checkStartupPin() enters the
  // unlocked branch (`!startLocked`), proving the PIN was valid there.
  let projectsTimer
  await Promise.race([
    backend.projectsArrived.finally(() => clearTimeout(projectsTimer)),
    new Promise((_, reject) => {
      projectsTimer = setTimeout(() => reject(new Error('Timed out waiting for authenticated /api/projects prefetch')), 30_000)
    }),
  ])
  // Advance past the 30-minute idle deadline while loadAppSettings() is awaited.
  await page.clock.setFixedTime(new Date('2026-01-01T00:31:00Z'))
  backend.resolveSettings()
  await page.locator('.lock-screen-profile-dropdown').waitFor({ state: 'visible', timeout: 30_000 })
  await page.waitForTimeout(200)
  assert.equal(await page.evaluate(() => window.__shellAt), undefined, 'shell must never have rendered')
  assert.equal(await page.locator('.top-bar').count(), 0, 'expired PIN during startup must not reveal the shell')
})

})
