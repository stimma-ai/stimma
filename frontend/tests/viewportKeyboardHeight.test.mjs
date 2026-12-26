import assert from 'node:assert/strict'
import test from 'node:test'
import 'vue'

// iOS overlays the software keyboard instead of resizing the page: only the
// visual viewport shrinks. A field in a scrolling area keeps the layout still
// and scrolls above the keyboard; a field scrolling can't reach lifts the
// shell (--app-height). An iPhone Duo's inner screen.
async function fixture(t, { width = 951, height = 669 } = {}) {
  const originals = ['window', 'document', 'getComputedStyle'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)])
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
      style: { setProperty(k, v) { style[k] = v }, removeProperty(k) { delete style[k] } },
      toggleAttribute(name, on) { if (on) attrs.add(name); else attrs.delete(name) },
    },
    addEventListener(type, fn) { (docListeners[type] ??= []).push(fn) },
  }
  const body = { parentElement: null }
  doc.body = body
  Object.defineProperty(globalThis, 'getComputedStyle', { configurable: true, value: (el) => el.computed ?? { overflowY: 'visible', paddingBottom: '0px' } })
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
    // A field at y=top in the content of a scroller filling the screen below a header.
    focusInScroller(top) {
      const scroller = {
        parentElement: body, scrollTop: 0, scrollHeight: 900, clientHeight: 609,
        style: { paddingBottom: '' },
        get computed() { return { overflowY: 'auto', paddingBottom: this.style.paddingBottom || '24px' } },
        getBoundingClientRect: () => ({ top: 60, bottom: 669 }),
      }
      const field = {
        tagName: 'TEXTAREA', parentElement: scroller, closest: () => null,
        getBoundingClientRect: () => ({ top: top - scroller.scrollTop, bottom: top - scroller.scrollTop + 100 }),
      }
      doc.activeElement = field
      return scroller
    },
    // A composer pinned to the bottom, outside any scroller.
    focusPinned() {
      doc.activeElement = { tagName: 'TEXTAREA', parentElement: body, closest: () => null, getBoundingClientRect: () => ({ top: 600, bottom: 650 }) }
    },
    blur() { doc.activeElement = null },
    visible(h) { visual.height = h; vvListeners.forEach(fn => fn()) },
  }
}

test('a field in a scrolling area: the layout stays, the area scrolls the field above the keyboard', async (t) => {
  const f = await fixture(t)
  assert.equal(f.style['--app-height'], undefined)
  const scroller = f.focusInScroller(400)
  f.visible(669)
  f.visible(300)
  assert.equal(f.viewport.keyboardOpen.value, true)
  assert.ok(f.attrs.has('data-keyboard'))
  assert.equal(f.style['--app-height'], undefined, 'nothing resizes')
  // Room for the keyboard under the content: 669 - 300 covered, on top of its own 24px.
  assert.equal(scroller.style.paddingBottom, '393px')
  // The field's first lines (64px) end 16px above the keyboard.
  assert.equal(scroller.scrollTop, 400 + 64 - (300 - 16))
  f.blur()
  f.visible(669)
  assert.equal(f.viewport.keyboardOpen.value, false)
  assert.ok(!f.attrs.has('data-keyboard'))
  assert.equal(scroller.style.paddingBottom, '', 'its own padding comes back')
})

test('a field scrolling cannot reach lifts the shell to the visible height', async (t) => {
  const f = await fixture(t)
  f.focusPinned()
  f.visible(669)
  f.visible(300)
  assert.equal(f.viewport.keyboardOpen.value, true)
  assert.equal(f.style['--app-height'], '300px')
  f.blur()
  f.visible(669)
  assert.equal(f.style['--app-height'], undefined)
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
