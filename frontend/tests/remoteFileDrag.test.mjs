import assert from 'node:assert/strict'
import test from 'node:test'
import { build } from 'vite'

// Exercise the real composable with only its shell/network dependencies replaced.
const result = await build({
  configFile: false, logLevel: 'silent',
  build: { write: false, minify: false, lib: { entry: 'src/composables/useDesktopDrag.ts', formats: ['es'] } },
  plugins: [{ name: 'fixture', enforce: 'pre',
    resolveId(id) {
      if (/^(vue|\.\/useMediaApi|\.\.\/apiConfig|\.\.\/desktop|\.\/useProfile|\.\/useMultiDevice|\.\/useToasts)$/.test(id)) return '\0fixture'
    },
    load(id) { if (id === '\0fixture') return `
      const s = globalThis.dragFixture;
      export const ref = value => ({value});
      export const useMediaApi = () => ({getMediaItem: async () => null});
      export const getApiBase = () => '/api';
      export const isDesktop = () => true;
      export const initApiConfig = async () => {};
      export const desktop = s.desktop;
      export const getCurrentDbGuid = () => s.profile;
      export const useMultiDevice = () => s;
      export const addToast = () => {};
    ` },
  }],
})
const code = (Array.isArray(result) ? result[0] : result).output.find(x => x.type === 'chunk').code

test('remote reveal and drag use local copies, isolate devices, and cold drags start once the copy lands', async () => {
  const calls = [], requests = []
  globalThis.dragFixture = {
    profile: 'profile-a', isRemote: { value: true }, activeDeviceId: { value: 'server-a' },
    desktop: {
      cacheRemoteFile: async (name, bytes) => { assert.equal(name, 'picture.png'); assert.equal(bytes.length, 3); return `/tmp/copy-${requests.length}.png` },
      revealItemInDir: async path => calls.push(['reveal', path]),
      startNativeDrag: async paths => calls.push(['drag', ...paths]),
    },
  }
  const previousFetch = globalThis.fetch
  globalThis.fetch = async url => {
    requests.push(url)
    return new Response(new Uint8Array([1, 2, 3]), { headers: { 'content-disposition': "inline; filename*=UTF-8''picture.png" } })
  }
  try {
    const { useDesktopDrag } = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`)
    await new Promise(resolve => setTimeout(resolve, 0))
    const drag = useDesktopDrag()
    await drag.revealMediaFile(7, '/server/picture.png')
    assert.deepEqual(requests, ['/api/db/profile-a/media/7/file'])
    assert.deepEqual(calls, [['reveal', '/tmp/copy-1.png']])
    let prevented = false
    const operation = drag.handleDragStart({ preventDefault() { prevented = true } }, 7, '/server/picture.png')
    assert.equal(prevented, true)
    assert.deepEqual(calls.at(-1), ['drag', '/tmp/copy-1.png'])
    await operation
    globalThis.dragFixture.activeDeviceId.value = 'server-b'
    calls.length = 0
    await drag.handleDragStart({ preventDefault() {} }, 7, '/server/picture.png')
    assert.equal(requests.length, 2)
    assert.deepEqual(calls, [['drag', '/tmp/copy-2.png']], 'cold remote drag starts with the fresh local copy, no second drag needed')
    calls.length = 0
    await drag.revealMediaFile(7, '/server/picture.png')
    assert.equal(requests.length, 2)
    assert.deepEqual(calls, [['reveal', '/tmp/copy-2.png']])
    globalThis.dragFixture.profile = 'profile-b'
    await drag.revealMediaFile(7, '/server/picture.png')
    assert.equal(requests.at(-1), '/api/db/profile-b/media/7/file')
    globalThis.dragFixture.profile = 'unavailable'
    globalThis.fetch = async () => new Response('', { status: 503 })
    const beforeFailure = calls.length
    await assert.rejects(drag.revealMediaFile(7, '/server/picture.png'), /local copy/)
    await drag.handleMultiDragStart({ preventDefault() {} }, [7, 8], ['/server/a', '/server/b'])
    assert.equal(calls.length, beforeFailure, 'failed transfers never reveal or drag server paths')
    globalThis.dragFixture.isRemote.value = false
    await drag.revealMediaFile(7, '/local/original.png')
    assert.deepEqual(calls.at(-1), ['reveal', '/local/original.png'])
  } finally { globalThis.fetch = previousFetch; delete globalThis.dragFixture }
})

test('remote open uses a local copy, local open uses the original', async () => {
  const calls = []
  globalThis.dragFixture = {
    profile: 'profile-open', isRemote: { value: true }, activeDeviceId: { value: 'server-open' },
    desktop: {
      cacheRemoteFile: async () => '/tmp/open-copy.png',
      openPath: async path => calls.push(['open', path]),
    },
  }
  const previousFetch = globalThis.fetch
  globalThis.fetch = async () => new Response(new Uint8Array([1]), { headers: { 'content-disposition': 'inline; filename="p.png"' } })
  try {
    const { useDesktopDrag } = await import(`data:text/javascript;base64,${Buffer.from(code + '\n//open').toString('base64')}`)
    await new Promise(resolve => setTimeout(resolve, 0))
    const drag = useDesktopDrag()
    await drag.openMediaFile(9, '/server/p.png')
    assert.deepEqual(calls, [['open', '/tmp/open-copy.png']])
    globalThis.dragFixture.isRemote.value = false
    await drag.openMediaFile(9, '/local/p.png')
    assert.deepEqual(calls.at(-1), ['open', '/local/p.png'])
  } finally { globalThis.fetch = previousFetch; delete globalThis.dragFixture }
})

test('remote prewarmDragSnapshot does not eagerly download media and clearRemoteDragCache wipes drag cache', async () => {
  const requests = []
  let clearedCount = 0
  let cacheRemoteCount = 0
  const seenGenerations = []
  let mainGen = 7
  globalThis.dragFixture = {
    profile: 'profile-hygiene', isRemote: { value: true }, activeDeviceId: { value: 'server-hygiene' },
    desktop: {
      getDragCacheGeneration: async () => mainGen,
      cacheRemoteFile: async (_name, _bytes, expectedGeneration) => {
        cacheRemoteCount += 1
        seenGenerations.push(expectedGeneration)
        return `/tmp/drag-${cacheRemoteCount}.png`
      },
      startNativeDrag: async () => {},
      clearDragCache: async () => { mainGen += 1; clearedCount += 1 },
    },
  }
  const previousFetch = globalThis.fetch
  globalThis.fetch = async url => {
    requests.push(url)
    return new Response(new Uint8Array([9, 8, 7]), { headers: { 'content-disposition': 'inline; filename="slide.png"' } })
  }
  try {
    const { useDesktopDrag, clearRemoteDragCache } = await import(`data:text/javascript;base64,${Buffer.from(code + '\n//hygiene').toString('base64')}`)
    await new Promise(resolve => setTimeout(resolve, 0))
    const drag = useDesktopDrag()
    // Viewing a slide in remote mode calls prewarmDragSnapshot; must NOT download original media into dragCache
    drag.prewarmDragSnapshot(42)
    await new Promise(resolve => setTimeout(resolve, 10))
    assert.equal(requests.length, 0, 'remote slide view must not eagerly fetch full media into dragCache')
    assert.equal(cacheRemoteCount, 0)
    // Actual dragstart fetches on-demand (kicks off async copy without blocking gesture)
    await drag.handleDragStart({ preventDefault() {} }, 42, '/server/slide.png')
    await new Promise(resolve => setTimeout(resolve, 10))
    assert.equal(requests.length, 1)
    assert.equal(cacheRemoteCount, 1)
    assert.deepEqual(seenGenerations, [7])
    // Permanent deletion clears both in-memory snapshot cache and OS temp dragCache
    await clearRemoteDragCache([42])
    assert.equal(clearedCount, 1)
  } finally { globalThis.fetch = previousFetch; delete globalThis.dragFixture }
})


test('releasing the button before a remote copy lands skips the drag and keeps the copy', async () => {
  const calls = []
  let finishFetch
  const listeners = {}
  globalThis.window = {
    addEventListener: (type, fn) => { (listeners[type] ||= new Set()).add(fn) },
    removeEventListener: (type, fn) => { listeners[type]?.delete(fn) },
  }
  globalThis.dragFixture = {
    profile: 'profile-release', isRemote: { value: true }, activeDeviceId: { value: 'server-release' },
    desktop: {
      getDragCacheGeneration: async () => 1,
      cacheRemoteFile: async () => '/tmp/release-copy.png',
      startNativeDrag: async paths => calls.push(['drag', ...paths]),
      onDragCacheCleared: () => {},
    },
  }
  const previousFetch = globalThis.fetch
  globalThis.fetch = () => new Promise(resolve => { finishFetch = () => resolve(new Response(new Uint8Array([1]), { headers: { 'content-disposition': 'inline; filename="r.png"' } })) })
  try {
    const { useDesktopDrag } = await import(`data:text/javascript;base64,${Buffer.from(code + '\n//release').toString('base64')}`)
    await new Promise(resolve => setTimeout(resolve, 0))
    const drag = useDesktopDrag()
    const pending = drag.handleDragStart({ preventDefault() {} }, 5, '/server/r.png')
    await new Promise(resolve => setTimeout(resolve, 0))
    for (const fn of [...(listeners.mouseup ?? [])]) fn({})
    let clickStopped = false
    for (const fn of [...(listeners.click ?? [])]) fn({ stopPropagation() { clickStopped = true }, preventDefault() {} })
    assert.equal(clickStopped, true, 'releasing a drag gesture does not also click the control')
    finishFetch()
    await pending
    await new Promise(resolve => setTimeout(resolve, 0))
    assert.deepEqual(calls, [], 'no drag starts after the button is released')
    assert.equal(['mouseup', 'pointerup', 'blur', 'mousemove', 'click'].reduce((n, t) => n + (listeners[t]?.size ?? 0), 0), 0, 'button listeners are removed')
    await drag.handleDragStart({ preventDefault() {} }, 5, '/server/r.png')
    assert.deepEqual(calls, [['drag', '/tmp/release-copy.png']], 'the cached copy drags immediately next time')
  } finally { globalThis.fetch = previousFetch; delete globalThis.dragFixture; delete globalThis.window }
})

test('a remote copy that fails before release still keeps the release from clicking', async () => {
  const listeners = {}
  globalThis.window = {
    addEventListener: (type, fn) => { (listeners[type] ||= new Set()).add(fn) },
    removeEventListener: (type, fn) => { listeners[type]?.delete(fn) },
  }
  globalThis.dragFixture = {
    profile: 'profile-fail', isRemote: { value: true }, activeDeviceId: { value: 'server-fail' },
    desktop: { getDragCacheGeneration: async () => 1, startNativeDrag: async () => { throw new Error('no drag') }, onDragCacheCleared: () => {} },
  }
  const previousFetch = globalThis.fetch
  globalThis.fetch = async () => new Response('', { status: 503 })
  try {
    const { useDesktopDrag } = await import(`data:text/javascript;base64,${Buffer.from(code + '\n//fail').toString('base64')}`)
    await new Promise(resolve => setTimeout(resolve, 0))
    await useDesktopDrag().handleDragStart({ preventDefault() {} }, 6, '/server/f.png')
    for (const fn of [...(listeners.mouseup ?? [])]) fn({})
    let clickStopped = false
    for (const fn of [...(listeners.click ?? [])]) fn({ stopPropagation() { clickStopped = true }, preventDefault() {} })
    assert.equal(clickStopped, true, 'release after a failed copy is still not a click')
    await new Promise(resolve => setTimeout(resolve, 0))
    assert.equal(['mouseup', 'pointerup', 'blur', 'mousemove', 'click'].reduce((n, t) => n + (listeners[t]?.size ?? 0), 0), 0, 'listeners removed after release')
  } finally { globalThis.fetch = previousFetch; delete globalThis.dragFixture; delete globalThis.window }
})
