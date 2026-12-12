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

async function open(t, start) {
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
