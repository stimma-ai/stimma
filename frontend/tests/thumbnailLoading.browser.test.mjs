import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/thumbnailLoading.ts', import.meta.url)), name: 'ThumbnailLoadingTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const CLIPS = 400
const ids = Array.from({ length: CLIPS }, (_, i) => i + 1)
const html = `<stimma-media-group id="g" layout="rows">${ids.map(n => `<stimma-media id="t${n}" ref="media:${n}"></stimma-media>`).join('')}</stimma-media-group>`
const picture = '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="teal"/></svg>'

/** `onThumbnail(route, name)` answers each thumbnail request. */
async function open(t, onThumbnail) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1000, height: 800 } })
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
    if (url.pathname.includes('thumbnail')) return onThumbnail(route, url.pathname.split('/').pop())
    if (url.pathname.includes('markers')) return route.fulfill({ json: [] })
    if (url.pathname.includes('/50')) {
      return route.fulfill({ json: { type: 'contact_sheet', version: 1, title: 'Clips', asset_id: null, html,
        members: Object.fromEntries(ids.map(id => [id, { media_id: id, asset_id: null, file_hash: `clip${id}`, file_path: null, file_format: 'mp4', width: 320, height: 180, duration: 5, has_alpha: false }])) } })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('http://thumbs.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return page
}

const tilesOnScreen = page => page.evaluate(() => {
  const tiles = [...document.querySelectorAll('figure[data-kid]')].filter(tile => {
    const r = tile.getBoundingClientRect()
    return r.width && r.bottom > 0 && r.top < innerHeight
  })
  return { tiles: tiles.length, missing: tiles.filter(tile => !tile.querySelector('img')?.naturalWidth).length }
})
const scrollToEnd = (page, steps) => page.evaluate(async steps => {
  const scroller = [...document.querySelectorAll('.overflow-y-auto')].find(el => el.scrollHeight > el.clientHeight + 1000)
  for (let step = 1; step <= steps; step++) {
    scroller.scrollTop = scroller.scrollHeight * step / steps
    await new Promise(requestAnimationFrame)
  }
}, steps)

test('scrolling a sheet of hundreds of videos loads what is on screen, not everything passed on the way', { timeout: 30000 }, async t => {
  const requested = []
  // A video's first thumbnail takes the server a moment.
  const page = await open(t, async (route, name) => {
    requested.push(name)
    await new Promise(resolve => setTimeout(resolve, 60))
    await route.fulfill({ contentType: 'image/svg+xml', body: picture }).catch(() => {})
  })
  const loading = new Set()
  let most = 0
  page.on('request', request => {
    if (!request.url().includes('thumbnail')) return
    loading.add(request)
    most = Math.max(most, loading.size)
  })
  page.on('requestfinished', request => loading.delete(request))
  page.on('requestfailed', request => loading.delete(request))
  await page.evaluate(() => window.thumbs.show('sheet'))
  const onScreen = () => tilesOnScreen(page)
  await expect.poll(async () => (await onScreen()).tiles).toBeGreaterThan(5)
  await expect.poll(async () => (await onScreen()).missing).toBe(0)

  await scrollToEnd(page, 30)
  await expect.poll(async () => (await onScreen()).missing, { timeout: 2500 }).toBe(0)
  // Four, plus any whose cancellation is still being reported; 60+ when nothing holds them back.
  assert.ok(most < 20, `${most} thumbnails loading at once`)
  assert.ok(requested.length < CLIPS / 2, `${requested.length} of ${CLIPS} thumbnails requested`)
})

test('slow thumbnails scrolled past give up their place, and load again on the way back', { timeout: 30000 }, async t => {
  const held = []
  let holding = true
  const page = await open(t, (route, name) => {
    if (holding) { held.push(name); return }
    return route.fulfill({ contentType: 'image/svg+xml', body: picture }).catch(() => {})
  })
  await page.evaluate(() => window.thumbs.show('sheet'))
  await expect.poll(() => held.length).toBe(4)
  holding = false
  await scrollToEnd(page, 1)
  await expect.poll(async () => (await tilesOnScreen(page)).missing, { timeout: 2500 }).toBe(0)
  await page.evaluate(() => document.querySelector('figure[data-kid="t1"]').scrollIntoView())
  await expect.poll(async () => (await tilesOnScreen(page)).missing, { timeout: 2500 }).toBe(0)
})

test('the slideshow loads its thumbnails before the page it covers', { timeout: 30000 }, async t => {
  const page = await open(t, () => {})
  const first = await page.evaluate(async () => {
    const order = []
    const add = (name, top, parent) => {
      const el = document.createElement('div')
      el.style.cssText = `position: fixed; left: 480px; top: ${top}px; width: 40px; height: 40px`
      parent.append(el)
      window.thumbs.enqueueThumbnail(() => el).admitted.then(() => order.push(name))
    }
    for (let i = 0; i < 6; i++) add(`page${i}`, 380, document.body)
    const slideshow = document.body.appendChild(document.createElement('div'))
    slideshow.dataset.slideshow = ''
    add('strip', 750, slideshow)
    await new Promise(resolve => setTimeout(resolve, 200))
    return order
  })
  assert.equal(first[0], 'strip')
  assert.equal(first.length, 4)
})

test('a thumbnail nobody is waiting for any more stops loading', { timeout: 30000 }, async t => {
  const page = await open(t, () => {}) // never answers
  const started = name => page.waitForRequest(request => request.url().includes(name))
  const dropped = name => page.waitForEvent('requestfailed', { predicate: request => request.url().includes(name), timeout: 3000 })

  // A tile that left the page.
  let start = started('/left')
  await page.evaluate(() => window.thumbs.show('picture'))
  await start
  let drop = dropped('/left')
  await page.evaluate(() => window.thumbs.show(''))
  await drop

  // The scrubber strip of a video already left.
  await page.evaluate(() => window.thumbs.show('scrubber'))
  start = started('/strip1')
  await page.evaluate(() => window.thumbs.strip('/thumbnail/strip1'))
  await start
  drop = dropped('/strip1')
  await page.evaluate(() => window.thumbs.strip(''))
  await drop

  // The drag picture of an item already stepped past.
  start = started('/drag1')
  await page.evaluate(() => window.thumbs.preloadDragPreview('/thumbnail/drag1'))
  await start
  drop = dropped('/drag1')
  await page.evaluate(() => window.thumbs.preloadDragPreview('/thumbnail/drag2'))
  await drop

  // A closed video's poster.
  start = started('/poster')
  await page.evaluate(() => {
    window.clip = Object.assign(document.createElement('video'), { poster: '/thumbnail/poster' })
    document.body.append(window.clip)
  })
  await start
  drop = dropped('/poster')
  await page.evaluate(() => { window.clip.remove(); window.thumbs.teardownMediaElement(window.clip) })
  await drop
})
