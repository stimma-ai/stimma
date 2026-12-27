import assert from 'node:assert/strict'
import test from 'node:test'
import 'vue'

// An iPhone Duo's inner screen. The phone shells shrink the whole window for
// the keyboard; a browser shrinks only the visual viewport. Either way the
// shell keeps its full height, a field in a scrolling area scrolls (or the
// shell slides up) above the keyboard, and only a field scrolling can't reach
// shrinks the shell.
async function fixture(t, { width = 951, height = 669 } = {}) {
  const originals = ['window', 'document', 'getComputedStyle', 'requestAnimationFrame'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)])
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
  Object.defineProperty(globalThis, 'requestAnimationFrame', { configurable: true, value: () => 0 })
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
    focusInScroller(top, areaTop = 20) {
      const scroller = {
        parentElement: body, scrollTop: 0, scrollHeight: 900, clientHeight: 609,
        style: { paddingBottom: '' },
        get computed() { return { overflowY: 'auto', paddingBottom: this.style.paddingBottom || '24px' } },
        getBoundingClientRect: () => ({ top: areaTop, bottom: 669 }),
        closest: () => ({}),
      }
      const field = {
        tagName: 'TEXTAREA', parentElement: scroller, closest: () => null,
        getBoundingClientRect: () => ({ top: top - scroller.scrollTop, bottom: top - scroller.scrollTop + 100 }),
      }
      doc.activeElement = field
      return scroller
    },
    // A composer pinned to the bottom, outside any scroller.
    focusPinned(top = 600) {
      doc.activeElement = { tagName: 'TEXTAREA', parentElement: body, closest: () => null, getBoundingClientRect: () => ({ top, bottom: 650 }) }
    },
    blur() { doc.activeElement = null },
    visible(h) { visual.height = h; vvListeners.forEach(fn => fn()) },
    // The phone shells: the window shrinks with the visual viewport.
    resize(h) { globalThis.window.innerHeight = h; visual.height = h; vvListeners.forEach(fn => fn()) },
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
  assert.equal(f.style['--app-height'], '669px', 'nothing resizes')
  assert.equal(f.viewport.keyboardSlid.value, false)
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

test('a window the keyboard shrinks keeps the layout at full height, and gives it back after', async (t) => {
  const f = await fixture(t)
  f.focusInScroller(100)
  f.resize(669)
  f.resize(269)
  assert.equal(f.style['--app-height'], '669px')
  f.blur()
  f.resize(269)
  assert.equal(f.style['--app-height'], '669px', 'still held while the keyboard closes')
  f.resize(669)
  assert.equal(f.style['--app-height'], undefined)
  assert.equal(f.viewport.keyboardOpen.value, false)
})

test('when headers leave the scrolling area a sliver, the shell slides up until it starts at the top', async (t) => {
  const f = await fixture(t)
  f.focusInScroller(190, 180)
  f.resize(669)
  f.resize(269)
  assert.equal(f.viewport.keyboardSlid.value, true)
  assert.equal(f.style['--app-shift'], '172px')
  assert.equal(f.style['--app-height'], '669px')
  f.blur()
  f.resize(669)
  assert.equal(f.viewport.keyboardSlid.value, false)
  assert.equal(f.style['--app-shift'], undefined)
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

test('a tall draft pinned to the bottom lifts the shell though its first line still shows', async (t) => {
  const f = await fixture(t)
  f.focusPinned(200)
  f.resize(669)
  f.resize(300)
  assert.ok(f.attrs.has('data-keyboard-lifted'))
})

test('a dock at the bottom that scrolls itself lifts the shell, and gets no keyboard padding on top', async (t) => {
  const f = await fixture(t)
  // Its area starts below the keyboard line, with nothing left to scroll.
  const dock = f.focusInScroller(560, 540)
  Object.defineProperty(dock, 'scrollTop', { get: () => 0, set() {} })
  f.resize(669)
  f.resize(300)
  assert.ok(f.attrs.has('data-keyboard-lifted'))
  assert.equal(f.style['--app-height'], '300px')
  assert.equal(dock.style.paddingBottom, '')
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
