import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Each browser screen (Assets, Trash, saved views, collections) is a
// persistent tab: leaving and coming back keeps its grid, scroll and filters,
// and a hidden one never loads another screen's id.

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, lib: { entry: fileURLToPath(new URL('./fixtures/browserTabs.ts', import.meta.url)), name: 'BrowserTabsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const TOTAL = 600
function asset(id) {
  return { id, asset_id: id, media_id: id, file_hash: `h${id}`, format: 'png', media_type: 'image', width: 512, height: 512, created_at: '2026-01-01T00:00:00Z', file_size: 1 }
}
function page(query) {
  const number = Number(query.get('page') || 1)
  const size = Number(query.get('page_size') || 50)
  const start = (number - 1) * size
  const items = []
  for (let index = start; index < Math.min(TOTAL, start + size); index++) items.push(asset(TOTAL - index))
  return { items, total: TOTAL }
}

async function open(t, start, respond = () => undefined) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const tab = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  const errors = []
  tab.on('pageerror', error => errors.push(error.message))
  const reads = []
  await tab.route('**/*', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (/thumbnail|\/file$/.test(path)) return route.fulfill({ status: 404, body: '' }).catch(() => {})
    reads.push(path)
    let answer = []
    if (path.startsWith('/api/media/')) answer = asset(Number(path.split('/').pop()))
    if (path === '/api/assets/browse' || path === '/api/trash') answer = page(url.searchParams)
    else if (path === '/api/assets/browse/ids') answer = { ids: [] }
    else if (/^\/api\/saved-views\/\d+$/.test(path)) {
      const id = Number(path.split('/').pop())
      answer = { id, name: `View ${id}`, project_id: null, filters: {}, sort_by: 'created_desc' }
    } else if (/^\/api\/collections\/\d+$/.test(path)) {
      const id = Number(path.split('/').pop())
      answer = { id, name: `Collection ${id}`, sections: [], items: [], asset_count: 0 }
    } else if (path === '/api/settings') answer = {}
    answer = await respond(path, url.searchParams, route.request()) ?? answer
    return route.fulfill({ json: answer }).catch(() => {})
  })
  await tab.goto(`http://browser-tabs.test/?start=${encodeURIComponent(start)}`)
  for (const item of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await tab.addStyleTag({ content: String(item.source) })
  await tab.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  const push = async path => {
    await tab.evaluate(path => window.browserTabsTest.router.push(path), path)
    await tab.waitForTimeout(300)
  }
  return { tab, reads, errors, push }
}

const scroller = tab => tab.evaluate(() => {
  const el = [...document.querySelectorAll('.vue-recycle-scroller')].find(e => e.offsetParent)
  if (!el) return null
  el.__mark ??= Math.random().toString(36).slice(2)
  return { mark: el.__mark, top: el.scrollTop }
})

test('Assets keeps its grid and scroll across a trip away', async t => {
  const { tab, reads, push } = await open(t, '/browse')
  await expect(tab.locator('[data-testid^="media-grid-item-"]').first()).toBeAttached({ timeout: 15_000 })
  await tab.evaluate(() => { [...document.querySelectorAll('.vue-recycle-scroller')].find(e => e.offsetParent).scrollTop = 3000 })
  await tab.waitForTimeout(400)
  const before = await scroller(tab)
  assert.ok(before.top > 0, 'scrolled')

  await push('/chat/7')
  await expect(tab.locator('#elsewhere')).toBeVisible()
  const readsBefore = reads.length
  await push('/browse')
  await tab.waitForTimeout(300)
  const after = await scroller(tab)
  assert.equal(after.mark, before.mark, 'the same grid, not a remounted one')
  assert.equal(after.top, before.top, 'scroll kept')
  const browseReads = reads.slice(readsBefore).filter(path => path === '/api/assets/browse')
  assert.ok(browseReads.length <= 1, `at most one silent refresh, saw ${browseReads.length}`)
})

test('a hidden saved view keeps its own view while another is open', async t => {
  const { tab, reads, push } = await open(t, '/saved-view/1')
  await expect(tab.locator('[data-testid^="media-grid-item-"]').first()).toBeAttached({ timeout: 15_000 })
  await push('/saved-view/2')
  await expect.poll(() => reads.includes('/api/saved-views/2')).toBe(true)
  await push('/saved-view/1')
  await push('/saved-view/2')
  const views = reads.filter(path => path.startsWith('/api/saved-views/'))
  assert.deepEqual(views, ['/api/saved-views/1', '/api/saved-views/2'], 'each view loads once, by its own id')
})

test('a hidden collection never loads the next screen\'s id', async t => {
  const { tab, reads, push } = await open(t, '/collections/1')
  await expect(tab.getByRole('heading', { name: 'Collection 1' })).toBeAttached({ timeout: 15_000 })
  await push('/chat/9')
  await push('/collections/2')
  await push('/collections/1')
  const collections = reads.filter(path => /^\/api\/collections\/\d+$/.test(path))
  assert.deepEqual(collections, ['/api/collections/1', '/api/collections/2'])
})

test('only the active grid opens Compare after repeated tab switches', async t => {
  const { tab, reads, errors, push } = await open(t, '/browse')
  await expect(tab.locator('[data-testid^="media-grid-item-"]').first()).toBeAttached()
  for (const destination of ['/browse', '/collections/2', '/browse']) {
    await push('/trash')
    await push('/saved-view/1')
    await push(destination)
    reads.length = 0
    await tab.evaluate(() => window.dispatchEvent(new CustomEvent('media-compare', {
      detail: { leftMediaId: 599, rightMediaId: 600 },
    })))
    const overlays = tab.locator('[data-compare-canvas]')
    await expect(overlays).toHaveCount(1)
    await expect.poll(() => reads.filter(p => p.startsWith('/api/media/')).sort())
      .toEqual(['/api/media/599', '/api/media/600'])
    await tab.keyboard.press('Escape')
    await expect(overlays).toHaveCount(0)
  }
  assert.deepEqual(errors, [])
})

const tile = (tab, id) => tab.getByTestId(`media-grid-item-${id}`)
const selectedText = (tab, count) => tab.locator('.selection-info').filter({ hasText: new RegExp(`^\\s*${count} of \\d+ selected`) })

// A view that hides Done, backed by a server that knows what is marked.
async function openHidingDone(t, start) {
  const marked = new Set()
  let idReads = 0
  // Holds a path's next answer, already computed, until the returned release runs.
  const held = {}
  const hold = path => { let release; held[path] = new Promise(resolve => { release = resolve }); return release }
  const answered = async (path, answer) => { const gate = held[path]; delete held[path]; await gate; return answer }
  const visible = () => Array.from({ length: 40 }, (_, index) => asset(40 - index)).filter(item => !marked.has(item.id))
  const opened = await open(t, start, (path, query, request) => {
    if (path === '/api/markers') return [{ id: 1, name: 'Done', color: '#0d9488', icon_svg: '<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8"/></svg>' }]
    if (path.startsWith('/api/saved-views/')) return { id: 1, name: 'Not done', project_id: null, filters: { excludedMarkers: [1] }, sort_by: 'created_desc' }
    if (path === '/api/assets/browse/ids') { idReads++; return answered(path, { ids: visible().map(item => item.id) }) }
    if (path === '/api/assets/browse') return answered(path, { items: visible().slice(0, Number(query.get('page_size'))), total: visible().length })
    if (path.endsWith('/batch/markers')) {
      const body = request.postDataJSON()
      for (const id of body.asset_ids ?? body.media_ids) marked.add(id)
      return { status: 'success' }
    }
  })
  const { tab } = opened
  await expect(tile(tab, 40)).toBeVisible({ timeout: 15_000 })
  const announce = ids => tab.evaluate(ids => {
    for (const id of ids) window.browserTabsTest.broadcast('assets_updated', { asset_ids: [id], fields: ['markers'] })
  }, ids)
  const select = async ids => { for (const id of ids) await tile(tab, id).click({ modifiers: ['Control'] }) }
  return { ...opened, marked, announce, select, hold, idReads: () => idReads }
}

test('marking a selection out of the view leaves selection mode', async t => {
  const { tab, errors, announce, select, idReads } = await openHidingDone(t, '/saved-view/1')
  const ids = [40, 39, 38, 37]
  await select(ids)
  await expect(selectedText(tab, 4)).toBeVisible()
  await tab.locator('.multi-select-action-bar .marker-button').click()
  const before = idReads()
  await announce(ids)
  for (const id of ids) await expect(tile(tab, id)).toHaveCount(0)
  await expect(tab.locator('.multi-select-action-bar')).toHaveCount(0)
  assert.ok(idReads() - before <= 2, `one lookup and at most one follow-up, saw ${idReads() - before}`)

  // Selection starts over, with nothing left from before.
  await select([36])
  await expect(selectedText(tab, 1)).toBeVisible()
  assert.deepEqual(errors, [])
})

for (const start of ['/saved-view/1', '/trash']) test(`only the selected items that left the view are deselected (${start})`, async t => {
  const { tab, marked, announce, select } = await openHidingDone(t, start)
  await select([40, 39, 38, 37])
  // An update that moves nothing leaves the selection alone.
  await announce([20])
  await tab.waitForTimeout(300)
  await expect(selectedText(tab, 4)).toBeVisible()
  marked.add(40).add(39)
  await announce([40, 39])
  await expect(selectedText(tab, 2)).toBeVisible()
})

test('changes during a refresh or a lookup still reach the selection', async t => {
  const { tab, marked, announce, select, hold, idReads } = await openHidingDone(t, '/saved-view/1')
  await select([40])
  // 39 is picked from the old grid after the refresh that drops it has begun.
  const releaseGrid = hold('/api/assets/browse')
  marked.add(40).add(39)
  await announce([40])
  await select([39])
  await expect(selectedText(tab, 2)).toBeVisible()
  releaseGrid()
  await expect(tile(tab, 39)).toHaveCount(0)
  await expect(tab.locator('.multi-select-action-bar')).toHaveCount(0)

  // 37 leaves while the lookup for 38 is still out.
  await select([38, 37])
  const before = idReads()
  const releaseIds = hold('/api/assets/browse/ids')
  marked.add(38)
  await announce([38])
  await expect.poll(idReads).toBe(before + 1)
  marked.add(37)
  await announce([37])
  await expect(tile(tab, 37)).toHaveCount(0)
  releaseIds()
  await expect(tab.locator('.multi-select-action-bar')).toHaveCount(0)
})

test('items removed from an open collection leave its selection', async t => {
  let items = [asset(1), asset(2), asset(3)]
  const { tab } = await open(t, '/collections/1', path => path === '/api/collections/1'
    ? { id: 1, name: 'Collection 1', sections: [{ id: 5, name: 'Main', items }], items, asset_count: items.length } : undefined)
  const tiles = tab.locator('[data-collection-item]')
  await expect(tiles).toHaveCount(3, { timeout: 15_000 })
  for (const index of [0, 1]) await tiles.nth(index).click({ modifiers: ['Control'] })
  await expect(tab.locator('.selection-info')).toContainText('2')
  items = [asset(2), asset(3)]
  const announce = () => tab.evaluate(() => window.browserTabsTest.broadcast('collection_items_changed', { collection_id: 1 }))
  await announce()
  await expect(tab.locator('.selection-info')).toContainText('1')
  await tab.getByRole('button', { name: 'Add tags' }).click()
  const tagSearch = tab.getByPlaceholder(/tag/i)
  await expect(tagSearch).toBeVisible()
  items = [asset(3)]
  await announce()
  await expect(tagSearch).toHaveCount(0)
  await expect(tab.locator('.multi-select-action-bar')).toHaveCount(0)
})
