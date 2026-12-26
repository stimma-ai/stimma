import assert from 'node:assert/strict'
import test from 'node:test'
import 'vue'

// iOS overlays the software keyboard instead of resizing the page: only the
// visual viewport shrinks. The viewport module turns that into keyboardOpen and
// the --app-height the compact shell sizes to. An iPhone Duo's inner screen.
async function fixture(t, { width = 951, height = 669 } = {}) {
  const originals = ['window', 'document'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)])
  t.after(() => {
    for (const [key, descriptor] of originals) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else Reflect.deleteProperty(globalThis, key)
    }
  })
  const vvListeners = []
  const docListeners = {}
  const style = {}
  const attrs = new Set()
  const visual = { height, addEventListener(type, fn) { if (type === 'resize') vvListeners.push(fn) } }
  const doc = {
    activeElement: null,
    documentElement: {
      setAttribute() {},
      style: { setProperty(k, v) { style[k] = v } },
      toggleAttribute(name, on) { if (on) attrs.add(name); else attrs.delete(name) },
    },
    addEventListener(type, fn) { (docListeners[type] ??= []).push(fn) },
  }
  Object.defineProperty(globalThis, 'window', { configurable: true, value: {
    screen: { width, height }, innerWidth: width, innerHeight: height, scrollX: 0, scrollY: 0,
    visualViewport: visual, location: { search: '' },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    webkit: { messageHandlers: { stimma: { postMessage() {} } } },
    addEventListener() {},
    scrollTo(x, y) { this.scrollX = x; this.scrollY = y },
    matchMedia(query) {
      return {
        get matches() {
          if (query === '(pointer: coarse)') return true
          if (query === '(min-width: 1100px)') return width >= 1100
          return false
        },
        addEventListener() {},
      }
    },
  } })
  Object.defineProperty(globalThis, 'document', { configurable: true, value: doc })
  const { useViewport } = await import(`../src/composables/useViewport.ts?kbh=${Math.random()}`)
  return {
    viewport: useViewport(),
    style, attrs,
    focusTextarea() { doc.activeElement = { tagName: 'TEXTAREA' } },
    blur() { doc.activeElement = null },
    visible(h) { visual.height = h; vvListeners.forEach(fn => fn()) },
  }
}

test('a keyboard over a focused field is open; the shell gets the visible height', async (t) => {
  const f = await fixture(t)
  assert.equal(f.style['--app-height'], '669px')
  assert.equal(f.viewport.keyboardOpen.value, false)
  f.focusTextarea()
  f.visible(669)
  f.visible(300)
  assert.equal(f.viewport.keyboardOpen.value, true)
  assert.equal(f.style['--app-height'], '300px')
  assert.ok(f.attrs.has('data-keyboard'))
  f.blur()
  f.visible(669)
  assert.equal(f.viewport.keyboardOpen.value, false)
  assert.ok(!f.attrs.has('data-keyboard'))
})

test('a smaller window without a focused field is not a keyboard', async (t) => {
  const f = await fixture(t)
  f.visible(400)
  assert.equal(f.viewport.keyboardOpen.value, false)
  // A field focused in the already-small window has nothing to compare against.
  f.focusTextarea()
  f.visible(400)
  assert.equal(f.viewport.keyboardOpen.value, false)
})

test('a 951px phone screen is too narrow to dock the sidebar beside a detail', async (t) => {
  const f = await fixture(t)
  assert.equal(f.viewport.fitsRailBesideDetail.value, false)
})
