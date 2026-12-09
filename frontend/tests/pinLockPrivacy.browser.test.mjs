import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwind from 'tailwindcss'
import loadConfig from 'tailwindcss/loadConfig.js'
import { chromium } from '@playwright/test'

const root = fileURLToPath(new URL('..', import.meta.url))
const entry = `${root}/tests/fixtures/pinLockPrivacy.js`
const built = await build({
  configFile: false, root, logLevel: 'silent',
  plugins: [{
    name: 'pin-privacy-fixture', enforce: 'pre',
    resolveId(id, importer) {
      if (id.endsWith('pinLockPrivacy.js')) return entry
      if (importer?.endsWith('/usePinLock.js')) {
        if (id === './useProfile') return '\0profile'
        if (id === '../apiConfig') return '\0api'
        if (id === '../utils/storageKeys') return '\0keys'
      }
    },
    load(id) {
      if (id === '\0profile') return `let currentProfileId = 'protected'; export const getCurrentProfileId = () => currentProfileId; window.setProfileId = id => { currentProfileId = id }`
      if (id === '\0api') return `export const getApiBase = () => '/api'`
      if (id === '\0keys') return `export const makeGlobalKey = () => 'pin-cache'`
      if (id === entry) return `
        import { createApp, ref, h, Teleport, nextTick } from 'vue'
        import * as pin from '../../src/composables/usePinLock.js'
        import '../../src/style.css'
        const locked = ref(false)
        window.fetch = () => new Promise(() => {}) // The server never answers.
        let focused = true
        document.hasFocus = () => focused
        window.setFocused = value => { focused = value }
        window.lockEvents = 0
        window.addEventListener('pin-auto-locked', () => { locked.value = true; lockEvents++ })
        createApp({ setup: () => () => locked.value
          ? h('div', { id: 'lock' }, 'Enter PIN')
          : [h('div', { id: 'private' }, 'Private workspace'), h(Teleport, { to: 'body' }, h('div', { id: 'media', style: 'visibility: visible; position: fixed; inset: 0; z-index: 20000' }, 'Private media'))]
        }).mount('#app')
        window.pin = pin
        window.locked = locked
        window.nextTick = nextTick
        pin.syncPinTimeouts([{ id: 'protected', has_pin: true, pin_idle_timeout_minutes: 1 }])
        pin.cachePin('protected', '1234')
        pin.startIdleTracking()
      `
    },
  }],
  define: { 'process.env.NODE_ENV': '"production"' },
  css: { postcss: { plugins: [tailwind({ ...loadConfig(`${root}/tailwind.config.js`), content: [`${root}/src/**/*.{vue,js,ts}`] })] } },
  build: { write: false, lib: { entry, formats: ['iife'], name: 'PinPrivacyTest' } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(r => r.output)
const script = output.find(item => item.type === 'chunk').code
const css = output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css')).map(item => item.source).join('\n').replace(/@import[^;]+;/g, '')

async function fixture(t) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html data-theme="dark"><body><div id="app"></div></body></html>' }))
  await page.goto('http://pin-privacy.test/')
  // Install a second early: the fake clock ticks until paused, so pausing at the
  // install instant fails ("Cannot fast-forward to the past") once any time passes.
  await page.clock.install({ time: new Date('2025-12-31T23:59:59Z') })
  await page.clock.pauseAt(new Date('2026-01-01T00:00:00Z'))
  await page.addStyleTag({ content: css })
  await page.addScriptTag({ content: script })
  return page
}

const cache = page => page.evaluate(() => JSON.parse(sessionStorage.getItem('pin-cache')))

test('the exact idle deadline locks even when the policy request never answers', async t => {
  const page = await fixture(t)
  await page.clock.runFor(59_999)
  assert.equal(await page.locator('#private').count(), 1)
  await page.clock.runFor(1)
  assert.equal(await page.locator('#lock').count(), 1)
  assert.equal(await page.locator('#media').count(), 0)
  assert.deepEqual(await cache(page), {})
  assert.equal(await page.evaluate(() => lockEvents), 1)
})

for (const event of ['focus', 'mousedown', 'keydown', 'mousemove', 'touchstart', 'pageshow', 'stimma:app-active']) {
  test(`${event} after suspended timers cannot renew an expired PIN or expose a pre-lock frame`, async t => {
    const page = await fixture(t)
    // Move wall time without delivering the idle timer, as with OS sleep.
    await page.clock.setSystemTime(new Date('2026-01-01T00:01:01Z'))
    const immediate = await page.evaluate(type => {
      window.dispatchEvent(type === 'stimma:app-active' ? new CustomEvent(type, { detail: true }) : new Event(type, { cancelable: true }))
      return {
        covered: document.documentElement.hasAttribute('data-pin-privacy'),
        workspace: getComputedStyle(document.getElementById('private')).visibility,
        media: getComputedStyle(document.getElementById('media')).visibility,
        locked: locked.value,
      }
    }, event)
    assert.deepEqual(immediate, { covered: true, workspace: 'hidden', media: 'hidden', locked: true })
    assert.equal(await page.locator('#lock').count(), 1)
    assert.equal(await page.locator('#media').count(), 0)
    assert.deepEqual(await cache(page), {})
  })
}

test('an unfocused visible window remains readable and keeps the original idle deadline', async t => {
  const page = await fixture(t)
  const original = await cache(page)
  await page.clock.runFor(30_000)
  await page.evaluate(() => { setFocused(false); window.dispatchEvent(new Event('blur')) })
  assert.equal(await page.locator('#private').evaluate(el => getComputedStyle(el).visibility), 'visible')
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'visible')
  await page.evaluate(() => window.dispatchEvent(new Event('mousemove')))
  assert.deepEqual(await cache(page), original, 'unfocused activity must not extend the deadline')
  await page.clock.runFor(30_000)
  assert.equal(await page.locator('#lock').count(), 1)
  assert.equal(await page.locator('#lock').evaluate(el => getComputedStyle(el).visibility), 'visible')
  assert.equal(await page.locator('#media').count(), 0)
})

test('initializing an unlocked profile in an unfocused window leaves it visible', async t => {
  const page = await fixture(t)
  await page.evaluate(() => {
    pin.stopIdleTracking()
    setFocused(false)
    pin.cachePin('protected', '1234')
    pin.startIdleTracking()
  })
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'visible')
})

test('background snapshot is covered before expiry; a short return keeps the original deadline', async t => {
  const page = await fixture(t)
  const original = await cache(page)
  await page.clock.runFor(30_000)
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false })))
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'hidden')
  await page.evaluate(() => { setFocused(false); window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true })) })
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'visible')
  assert.deepEqual(await cache(page), original, 'focus must not count as activity')
  await page.clock.runFor(30_000)
  assert.equal(await page.locator('#lock').count(), 1)
})

test('real activity extends the deadline and repeated initialization installs no duplicate listeners', async t => {
  const page = await fixture(t)
  await page.clock.runFor(30_000)
  await page.evaluate(() => { pin.startIdleTracking(); window.dispatchEvent(new Event('keydown')) })
  await page.clock.runFor(59_999)
  assert.equal(await page.locator('#private').count(), 1)
  await page.clock.runFor(1)
  assert.equal(await page.locator('#lock').count(), 1)
  assert.equal(await page.evaluate(() => lockEvents), 1)
})

test('credentials checked by a request are expired synchronously too', async t => {
  const page = await fixture(t)
  await page.clock.setSystemTime(new Date('2026-01-01T00:01:01Z'))
  assert.equal(await page.evaluate(() => pin.getCachedPin('protected')), null)
  assert.equal(await page.locator('#lock').count(), 1)
})

test('the app gates all profile-owned global overlays on its lock state', () => {
  const app = readFileSync(`${root}/src/App.vue`, 'utf8')
  const gate = app.slice(app.indexOf('<template v-if="!isLocked && !showConnectionScreen">'), app.indexOf('  <!-- Mobile retains'))
  for (const name of ['ToastContainer', 'MediaDetailsModal', 'DirectoryPickerModal', 'FeedbackRoot', 'ReadinessPanel', 'BalanceCelebrationModal']) {
    assert.ok(gate.includes(`<${name}`), name)
  }
})

test('native suspension pre-covers the snapshot and retains it through a delayed wake', async t => {
  const page = await fixture(t)
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false })))
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'hidden')
  await page.clock.setSystemTime(new Date('2026-01-01T00:01:01Z'))
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true })))
  assert.equal(await page.locator('#lock').count(), 1)
  assert.equal(await page.locator('#media').count(), 0)
})

test('a second suspension cancels a pending reveal', async t => {
  const page = await fixture(t)
  await page.evaluate(() => {
    window.dispatchEvent(new Event('focus'))
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
  })
  assert.equal(await page.locator('#media').evaluate(el => getComputedStyle(el).visibility), 'hidden')
})

test('a proxy connection failure during PIN entry is not reported as a wrong PIN', async t => {
  const page = await fixture(t)
  const errors = await page.evaluate(async () => {
    const results = {}
    const responses = {
      unreachable: () => new Response('Request unavailable', { status: 502, headers: { 'X-Stimma-Proxy-Failure': 'upstream-unreachable' } }),
      timeout: () => new Response('Request unavailable', { status: 504, headers: { 'X-Stimma-Proxy-Failure': 'upstream-timeout' } }),
      unavailable: () => new Response('Request unavailable', { status: 503, headers: { 'X-Stimma-Proxy-Failure': 'unavailable' } }),
      reset: () => { throw new TypeError('Failed to fetch') },
      wrong: () => new Response(JSON.stringify({ detail: 'Invalid PIN' }), { status: 401 }),
    }
    for (const [name, respond] of Object.entries(responses)) {
      window.fetch = async () => respond()
      pin.requestPin('protected').catch(() => {})
      await pin.submitPin('1234')
      results[name] = pin.pinModalError.value
      pin.cancelPinEntry()
    }
    return results
  })
  assert.deepEqual(errors, {
    unreachable: 'Lost connection to the server',
    timeout: 'No response from the server',
    unavailable: 'Lost connection to the server',
    reset: 'Could not reach the server',
    wrong: 'Invalid PIN',
  })
})

test('shortening the configured limit applies immediately without a server round trip', async t => {
  const page = await fixture(t)
  await page.clock.runFor(30_000)
  await page.evaluate(() => pin.syncPinTimeouts([{ id: 'protected', has_pin: true, pin_idle_timeout_minutes: 0.25 }]))
  assert.equal(await page.locator('#lock').count(), 1)
})

test('profileRequiresPin and ensurePinForProfile fail closed on transient roster fetch errors', async t => {
  const page = await fixture(t)
  const results = await page.evaluate(async () => {
    // fixture() starts idle tracking against a never-resolving fetch; stop it
    // and drop that in-flight roster snapshot before installing test fetches.
    pin.stopIdleTracking()
    const resetRoster = () => window.dispatchEvent(new Event('stimma:workspace-changing'))
    const capture = promise => promise.then(
      value => ({ ok: true, value }),
      error => ({ ok: false, message: error?.message || String(error) }),
    )
    const out = {}

    // Network error rejects rather than returning false / null.
    resetRoster()
    window.fetch = async () => { throw new TypeError('Failed to fetch') }
    out.networkRequires = await capture(pin.profileRequiresPin('protected'))
    out.networkEnsure = await capture(pin.ensurePinForProfile('protected'))

    // Non-OK HTTP status rejects rather than failing open.
    resetRoster()
    window.fetch = async () => new Response('Service unavailable', { status: 503 })
    out.httpRequires = await capture(pin.profileRequiresPin('protected'))
    out.httpEnsure = await capture(pin.ensurePinForProfile('protected'))

    // Malformed payload without a profiles array rejects rather than failing open.
    resetRoster()
    window.fetch = async () => new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } })
    out.malformedRequires = await capture(pin.profileRequiresPin('protected'))

    // Roster entry missing explicit boolean has_pin rejects rather than failing open.
    resetRoster()
    window.fetch = async () => new Response(
      JSON.stringify({ profiles: [{ id: 'protected' }] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    )
    out.missingFlagRequires = await capture(pin.profileRequiresPin('protected'))

    // Duplicate profile IDs (e.g. conflicting has_pin values) reject rather than failing open.
    resetRoster()
    window.fetch = async () => new Response(
      JSON.stringify({ profiles: [{ id: 'protected', has_pin: false }, { id: 'protected', has_pin: true }] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    )
    out.duplicateIdRequires = await capture(pin.profileRequiresPin('protected'))

    // Once /profiles answers normally, protected and open profiles resolve accurately,
    // while an absent target profile still fails closed.
    resetRoster()
    window.fetch = async () => new Response(
      JSON.stringify({ profiles: [{ id: 'protected', has_pin: true }, { id: 'open', has_pin: false }] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    )
    out.missingTargetRequires = await capture(pin.profileRequiresPin('ghost'))
    out.protectedRequires = await capture(pin.profileRequiresPin('protected'))
    out.openRequires = await capture(pin.profileRequiresPin('open'))
    out.openEnsure = await capture(pin.ensurePinForProfile('open'))
    return out
  })

  assert.equal(results.networkRequires.ok, false)
  assert.equal(results.networkEnsure.ok, false)
  assert.equal(results.httpRequires.ok, false)
  assert.equal(results.httpEnsure.ok, false)
  assert.equal(results.malformedRequires.ok, false)
  assert.equal(results.missingFlagRequires.ok, false)
  assert.equal(results.duplicateIdRequires.ok, false)
  assert.equal(results.missingTargetRequires.ok, false)
  assert.deepEqual(results.protectedRequires, { ok: true, value: true })
  assert.deepEqual(results.openRequires, { ok: true, value: false })
  assert.deepEqual(results.openEnsure, { ok: true, value: null })
})

test('mobile shell receives privacy protection state and waits for post-lock paint before privacyReady', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html data-theme="dark"><body><div id="app"></div></body></html>' }))
  await page.goto('http://pin-privacy.test/')
  // Install a second early: the fake clock ticks until paused, so pausing at the
  // install instant fails ("Cannot fast-forward to the past") once any time passes.
  await page.clock.install({ time: new Date('2025-12-31T23:59:59Z') })
  await page.clock.pauseAt(new Date('2026-01-01T00:00:00Z'))
  await page.addStyleTag({ content: css })
  await page.evaluate(() => {
    window.nativeCalls = []
    window.webkit = {
      messageHandlers: {
        stimma: {
          async postMessage(message) {
            window.nativeCalls.push({
              ...message,
              locked: Boolean(document.getElementById('lock')),
              privateVisible: Boolean(document.getElementById('private')),
              covered: document.documentElement.hasAttribute('data-pin-privacy'),
            })
            return null
          },
        },
      },
    }
  })
  await page.addScriptTag({ content: script })

  // Startup synced PIN protection (locked before cachePin, unlocked after cachePin).
  assert.deepEqual(
    await page.evaluate(() =>
      window.nativeCalls
        .filter(c => c.method === 'setPrivacyProtection' || c.method === 'privacyReady')
        .map(c => [c.method, c.args]),
    ),
    [
      ['setPrivacyProtection', { enabled: true, locked: true }],
      ['setPrivacyProtection', { enabled: true, locked: false }],
    ],
  )

  // Background, expire PIN while suspended, then resume.
  await page.evaluate(() => {
    window.__stimmaPrivacyToken = 41
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
  })
  await page.clock.setSystemTime(new Date('2026-01-01T00:01:01Z'))
  await page.evaluate(() => {
    window.__stimmaPrivacyToken = 42
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true }))
  })

  // Expiry immediately notified native that the profile is locked so open
  // native sheets dismiss even without a background cycle.
  assert.deepEqual(
    await page.evaluate(() => window.nativeCalls.filter(c => c.method === 'setPrivacyProtection').at(-1)?.args),
    { enabled: true, locked: true },
  )

  // Before animation frames paint the lock screen, privacyReady must not fire.
  assert.equal(await page.evaluate(() => window.nativeCalls.some(c => c.method === 'privacyReady')), false)

  // Advance through two animation frames so the lock screen has painted.
  await page.clock.runFor(50)
  const readyCall = await page.evaluate(() => window.nativeCalls.find(c => c.method === 'privacyReady'))
  assert.ok(readyCall, 'expected privacyReady after post-resume paint')
  assert.deepEqual(readyCall.args, { token: 42 })
  assert.equal(readyCall.locked, true)
  assert.equal(readyCall.privateVisible, false)
  assert.equal(readyCall.covered, false)

  // A second suspension before frames complete cancels privacyReady.
  await page.evaluate(() => {
    window.nativeCalls.length = 0
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true }))
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
  })
  await page.clock.runFor(50)
  assert.equal(await page.evaluate(() => window.nativeCalls.some(c => c.method === 'privacyReady')), false)

  // Switching from one locked PIN screen to another locked PIN screen stays in
  // the same document and must still emit privacyReady after background/resume.
  await page.evaluate(() => {
    window.nativeCalls.length = 0
    pin.syncPinTimeouts([
      { id: 'protected', has_pin: true, pin_idle_timeout_minutes: 1 },
      { id: 'other-protected', has_pin: true, pin_idle_timeout_minutes: 1 },
    ])
    window.setProfileId('other-protected')
    window.dispatchEvent(new CustomEvent('profile-changed', { detail: { profileId: 'other-protected' } }))
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true }))
  })
  await page.clock.runFor(50)
  assert.equal(await page.evaluate(() => document.documentElement.hasAttribute('data-pin-privacy')), false)
  assert.equal(await page.evaluate(() => window.nativeCalls.some(c => c.method === 'privacyReady')), true)

  // Removing the PIN from the active protected profile disables native protection
  // only after resuming and painting a safe frame.
  await page.evaluate(() => {
    window.nativeCalls.length = 0
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
    pin.syncPinTimeouts([{ id: 'other-protected', has_pin: false }])
  })
  await page.clock.runFor(50)
  assert.deepEqual(
    await page.evaluate(() => window.nativeCalls.filter(c => c.method === 'setPrivacyProtection').map(c => c.args)),
    [],
  )
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true })))
  await page.clock.runFor(50)
  assert.deepEqual(
    await page.evaluate(() => window.nativeCalls.filter(c => c.method === 'setPrivacyProtection').map(c => c.args)),
    [{ enabled: false, locked: false }],
  )

  // Switching from an unlocked protected profile to an unprotected one before
  // navigation replaces the document keeps native protection and web cover armed,
  // and never emits privacyReady even if the outgoing PIN expires while old DOM stays mounted.
  await page.evaluate(() => {
    window.nativeCalls.length = 0
    window.setProfileId('protected')
    pin.syncPinTimeouts([{ id: 'protected', has_pin: true, pin_idle_timeout_minutes: 1 }])
    pin.cachePin('protected', '1234')
    window.setProfileId('kids')
    window.dispatchEvent(new CustomEvent('profile-changed', { detail: { profileId: 'kids' } }))
  })
  await page.clock.runFor(50)
  assert.equal(await page.evaluate(() => document.documentElement.hasAttribute('data-pin-privacy')), true)
  assert.deepEqual(
    await page.evaluate(() => window.nativeCalls.filter(c => c.method === 'setPrivacyProtection').map(c => c.args)),
    [
      { enabled: true, locked: true },
      { enabled: true, locked: false },
    ],
  )
  await page.evaluate(() => {
    window.nativeCalls.length = 0
    window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: false }))
  })
  await page.clock.setSystemTime(new Date('2026-01-01T00:05:00Z'))
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: true })))
  await page.clock.runFor(50)
  assert.equal(await page.evaluate(() => document.documentElement.hasAttribute('data-pin-privacy')), true)
  assert.equal(await page.evaluate(() => window.nativeCalls.some(c => c.method === 'privacyReady')), false)
  assert.deepEqual(
    await page.evaluate(() => window.nativeCalls.filter(c => c.method === 'setPrivacyProtection').map(c => c.args)),
    [{ enabled: true, locked: true }],
  )
})

const settingsEntry = `${root}/tests/fixtures/settingsSwitch.js`
const settingsBuilt = await build({
  configFile: false, root, logLevel: 'silent',
  plugins: [{
    name: 'settings-switch-fixture', enforce: 'pre',
    resolveId(id, importer) {
      if (id.endsWith('settingsSwitch.js')) return settingsEntry
      if (importer?.endsWith('/SettingsModal.vue')) {
        if (id === './SettingsSidebar.vue') return '\0sidebar'
        if (id === '../ui/Modal.vue') return '\0modal'
        if (id.startsWith('./sections/') || id === '../PinEntryModal.vue' || id === '../ui/IconButton.vue' || id === '../ui/Button.vue' || id === '../ui/Spinner.vue') return '\0noop-comp'
        if (id === '../../composables/useWebSocket') return '\0ws'
        if (id === '../../composables/useTelemetry') return '\0telemetry'
        if (id === '../../composables/useAuth') return '\0auth'
        if (id === '../../composables/useCloudAccount') return '\0cloud'
        if (id === '../../composables/useAvailableModels') return '\0models'
        if (id === '../../composables/useToasts') return '\0toasts'
        if (id === '../../composables/useWildcards') return '\0wildcards'
        if (id === '../../composables/useViewport') return '\0viewport'
        if (id === '../../appConfig') return '\0appConfig'
      }
      if (importer?.endsWith('/useRouteRestore.js') && id === 'vue-router') return '\0router'
      if (importer?.endsWith('/useProfile.js') && id === '../desktop') return '\0desktop'
    },
    load(id) {
      if (id === '\0sidebar') return `import { h } from 'vue'; export default { props: ['profiles'], emits: ['switch-profile', 'select'], setup(props, { emit }) { return () => h('div', (props.profiles || []).map(p => h('button', { 'data-switch': p.id, onClick: () => emit('switch-profile', p.id) }, p.name))) } }`
      if (id === '\0modal') return `import { h } from 'vue'; export default { props: ['show'], setup(props, { slots }) { return () => props.show ? h('div', { id: 'settings-modal' }, [slots.header?.(), slots.default?.()]) : null } }`
      if (id === '\0noop-comp') return `export default { setup() { return () => null } }`
      if (id === '\0ws') return `export const useWebSocket = () => ({ on() {}, off() {} })`
      if (id === '\0telemetry') return `export const useTelemetry = () => ({ track() {} })`
      if (id === '\0auth') return `import { ref } from 'vue'; export const useAuth = () => ({ isAuthenticated: ref(false) })`
      if (id === '\0cloud') return `import { ref } from 'vue'; export const useCloudAccount = () => ({ cloudUser: ref(null), fetchCloudAccount: async () => {} })`
      if (id === '\0models') return `import { ref } from 'vue'; export const useAvailableModels = () => ({ models: ref([]), hasFetched: ref(false), fetchModels: async () => {} })`
      if (id === '\0toasts') return `export const addToast = () => {}`
      if (id === '\0wildcards') return `export const setWildcards = () => {}; export const setSegments = () => {}`
      if (id === '\0viewport') return `import { ref } from 'vue'; export const useViewport = () => ({ isCompact: ref(false) })`
      if (id === '\0appConfig') return `import { ref } from 'vue'; export const devModeRef = ref(false); export const setDevMode = () => {}`
      if (id === '\0router') return `export const useRouter = () => ({ replace() {} }); export const useRoute = () => ({ fullPath: '/', name: 'browse', meta: {} })`
      if (id === '\0desktop') return `export const desktop = { isDesktop: false }`
      if (id === settingsEntry) return `
        import { createApp, h, ref } from 'vue'
        import SettingsModal from '../../src/components/settings/SettingsModal.vue'
        import * as pin from '../../src/composables/usePinLock.js'
        import * as profile from '../../src/composables/useProfile.js'
        window.pin = pin
        window.profile = profile
        window.mountSettings = (initialSection = 'profiles') => {
          const show = ref(false)
          createApp({ setup: () => () => h(SettingsModal, { show: show.value, initialSection }) }).mount('#app')
          show.value = true
        }
      `
    },
  }, vue()],
  define: { 'process.env.NODE_ENV': '"production"' },
  build: { write: false, lib: { entry: settingsEntry, formats: ['iife'], name: 'SettingsSwitchTest' } },
})
const settingsScript = (Array.isArray(settingsBuilt) ? settingsBuilt : [settingsBuilt])
  .flatMap(r => r.output)
  .find(item => item.type === 'chunk').code

async function settingsFixture(t, { profiles, activeProfile, savedRoutes = {}, mobile = false }) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  t.after(() => assert.deepEqual(errors, []))
  let settingsLoads = []
  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/api/profiles')) {
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ profiles }) })
    }
    if (url.pathname.endsWith('/api/settings')) {
      settingsLoads.push(route.request().headers()['x-profile-id'] || '')
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ profiles, folders: [], tool_providers: [], llm: {}, background_work: {} }),
      })
    }
    if (url.pathname.startsWith('/api')) {
      return route.fulfill({ contentType: 'application/json', body: '{}' })
    }
    return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
  })
  await page.goto('http://pin-privacy.test/browse#old')
  await page.evaluate(({ activeProfile, savedRoutes, mobile }) => {
    localStorage.setItem('stimma_bundle_id', 'ai.stimma.stimma.test')
    localStorage.setItem('stimma_sandbox', 'default')
    localStorage.setItem('profileId', activeProfile)
    for (const [id, route] of Object.entries(savedRoutes)) {
      localStorage.setItem(`stimma_ai.stimma.stimma.test_default_${id}_last_route`, route)
    }
    if (mobile) {
      window.webkit = { messageHandlers: { stimma: { postMessage: async () => null } } }
    }
    window.__initialDocument = true
  }, { activeProfile, savedRoutes, mobile })
  await page.addScriptTag({ content: settingsScript })
  return { page, settingsLoads }
}

test('Settings switch from an unlocked protected profile with a saved fragment forces a full reload', async t => {
  const { page } = await settingsFixture(t, {
    profiles: [
      { id: 'protected', name: 'Protected', has_pin: true, pin_idle_timeout_minutes: 1 },
      { id: 'kids', name: 'Kids', has_pin: false },
    ],
    activeProfile: 'protected',
    savedRoutes: { kids: '/browse#saved' },
    mobile: true,
  })
  await page.evaluate(() => {
    window.pin.syncPinTimeouts([
      { id: 'protected', has_pin: true, pin_idle_timeout_minutes: 1 },
      { id: 'kids', has_pin: false },
    ])
    window.pin.cachePin('protected', '1234')
    window.mountSettings('profiles')
  })
  await page.locator('[data-switch="kids"]').waitFor()
  const reloaded = page.waitForEvent('load')
  await page.locator('[data-switch="kids"]').click()
  await reloaded
  assert.equal(page.url(), 'http://pin-privacy.test/browse#saved')
  assert.equal(await page.evaluate(() => window.__initialDocument), undefined)
  assert.equal(await page.evaluate(() => localStorage.getItem('profileId')), 'kids')
  assert.equal(await page.evaluate(() => document.documentElement.hasAttribute('data-pin-privacy')), false)
})
