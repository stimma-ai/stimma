// The lineage screen opens on the item's own line, shows every step's picture,
// and gives each picture the library's menu.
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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/lineageView.ts', import.meta.url)), name: 'LineageViewTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const media = (id, extra = {}) => ({ id, media_id: id, asset_id: id + 100, file_format: 'png', file_hash: `hash-${id}`, width: 64, height: 64, created_date: '2026-01-02T03:04:05', deleted_at: null, has_clip_embedding: false, markers: [], tags: [], ...extra })
const node = (id, kind = 'asset', extra) => ({ id, kind, depth: id - 3, media: media(id, extra) })
const edge = (source_id, target_id) => ({ source_id, target_id, task_type: 'image-to-image', relationship_type: 'derived', source_order: 0 })
// 1 (older version) -> 2 (intermediate) -> 3 (opened) -> 4; 5 is a sibling, 6 is in Trash.
const direct = () => ({ nodes: [node(1, 'revision'), node(2, 'intermediate', { asset_id: null }), node(3), node(4)], edges: [edge(1, 2), edge(2, 3), edge(3, 4)], truncated: false })
const all = () => { const d = direct(); return { nodes: [...d.nodes, node(5), { id: 6, kind: 'trashed', depth: 0, placeholder: true, media: { id: 6, file_format: 'png' } }, node(7)], edges: [...d.edges, edge(2, 5), edge(1, 6), edge(6, 7)], truncated: true } }

async function fixture(t) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } })
  page.setDefaultTimeout(5000)
  const errors = [], requests = [], state = { trashed: new Set(), markers: null, socket: null }
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.routeWebSocket('**/*', socket => { state.socket = socket })
  await page.route('**/*', async route => {
    const url = new URL(route.request().url()), path = url.pathname
    requests.push({ path, scope: url.searchParams.get('scope'), method: route.request().method(), body: route.request().postData() })
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
    if (path.endsWith('/lineage/tree')) {
      const tree = url.searchParams.get('scope') === 'direct' ? direct() : all()
      tree.nodes = tree.nodes.filter(n => !state.trashed.has(n.id))
      tree.edges = tree.edges.filter(e => !state.trashed.has(e.source_id) && !state.trashed.has(e.target_id))
      return route.fulfill({ json: tree })
    }
    const picture = path.match(/(?:hash-|media\/)(\d+)(?:\/(?:file|thumbnail))?$/)
    if (picture && /thumbnail|file/.test(path)) return route.fulfill({ contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256"><rect width="256" height="256" fill="hsl(${Number(picture[1]) * 50} 60% 55%)"/></svg>` })
    if (path.endsWith('/trash') && route.request().method() !== 'GET') { state.trashed.add(4); return route.fulfill({ json: { asset_ids: [104] } }) }
    if (path.endsWith('/markers/batch-get')) { await state.markers; return route.fulfill({ json: {} }) }
    if (path.includes('/faces')) return route.fulfill({ json: { faces: [] } })
    let match = path.match(/\/assets\/item\/(\d+)\/browser$/)
    if (match) return route.fulfill({ json: { ...media(Number(match[1]) - 100), id: Number(match[1]) } })
    match = path.match(/\/media\/(\d+)$/)
    if (match) return route.fulfill({ json: media(Number(match[1]), Number(match[1]) === 2 ? { asset_id: null } : {}) })
    if (/markers|collections|projects|tools|providers|chats|flows/.test(path)) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://lineage-view.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await expect(page.locator('img[src*="hash-3"]')).toBeVisible()
  return { page, requests, state }
}

const picture = (page, id) => page.locator(`.group img[src*="hash-${id}"]`)
const menu = page => page.locator('[data-context-menu]')

test('opens on this item and its ancestors, and widens to everything related', async t => {
  const { page, requests } = await fixture(t)
  const scopes = () => requests.filter(r => r.path.endsWith('/lineage/tree')).map(r => r.scope)
  assert.deepEqual(scopes(), ['direct'])
  for (const id of [1, 2, 3, 4]) await expect(picture(page, id)).toBeVisible()
  await expect(picture(page, 5)).toHaveCount(0)
  await expect(page.getByText('Intermediate')).toHaveCount(0)
  await expect(page.getByText('Older version')).toBeVisible()
  if (process.env.SHOTS) await page.screenshot({ animations: 'disabled', path: `${process.env.SHOTS}/direct.png` })

  await page.getByRole('radio', { name: 'Everything related' }).click()
  await expect(picture(page, 5)).toBeVisible()
  await expect(page.getByText('In Trash')).toBeVisible()
  assert.deepEqual(scopes(), ['direct', 'all'])
  if (process.env.SHOTS) await page.screenshot({ animations: 'disabled', path: `${process.env.SHOTS}/all.png` })
  await page.getByRole('radio', { name: 'This image' }).click()
  await expect(picture(page, 5)).toHaveCount(0)
})

test('right-clicking a picture opens its menu', async t => {
  const { page } = await fixture(t)
  await picture(page, 2).click({ button: 'right' })
  await expect(menu(page).getByRole('button', { name: 'Keep in All Assets' })).toBeVisible()
  if (process.env.SHOTS) await page.screenshot({ animations: 'disabled', path: `${process.env.SHOTS}/menu.png` })
  await menu(page).getByRole('button', { name: 'View lineage' }).click()
  await expect.poll(() => page.evaluate(() => window.lineageRoute())).toBe('/lineage/2')
})

test('the opened item does not offer the lineage already on screen', async t => {
  const { page } = await fixture(t)
  await picture(page, 3).click({ button: 'right' })
  await expect(menu(page).getByRole('button', { name: 'Move to trash' })).toBeVisible()
  await expect(menu(page).getByRole('button', { name: 'View lineage' })).toHaveCount(0)
})

test('the details popup has the same menu, over the popup', async t => {
  const { page } = await fixture(t)
  await picture(page, 4).click()
  const popup = page.getByRole('dialog')
  await popup.getByRole('button', { name: 'More actions' }).click()
  const trash = menu(page).getByRole('button', { name: 'Move to trash' })
  await expect(trash).toBeVisible()
  if (process.env.SHOTS) await page.screenshot({ animations: 'disabled', path: `${process.env.SHOTS}/popup.png` })
  await page.keyboard.press('Escape')
  await expect(menu(page)).toHaveCount(0)
  await expect(popup).toBeVisible()

  await popup.getByRole('button', { name: 'More actions' }).click()
  await trash.click()
  await expect(popup).toHaveCount(0)
  await expect(picture(page, 4)).toHaveCount(0)
  await expect(picture(page, 3)).toBeVisible()
})

test('an older version keeps its own picture while its asset is open in the editor', async t => {
  const { page } = await fixture(t)
  await page.evaluate(() => window.editAsset(101))
  await expect(picture(page, 1)).toBeVisible()
  await picture(page, 1).click()
  await expect(page.getByRole('dialog').locator('img[src*="hash-1"]').first()).toBeVisible()
  await expect(page.locator('img[src^="data:image"]')).toHaveCount(0)
})

test('something trashed while the graph is loading does not stay on it', async t => {
  const { page, requests, state } = await fixture(t)
  await expect.poll(() => !!state.socket).toBe(true)
  let release
  state.markers = new Promise(resolve => { release = resolve })
  const markers = page.waitForRequest(request => request.url().endsWith('/markers/batch-get'))
  await page.getByRole('radio', { name: 'Everything related' }).click()
  await markers
  state.trashed.add(5)
  state.socket.send(JSON.stringify({ event: 'asset_trashed', data: { asset_id: 105 } }))
  await page.waitForTimeout(100)
  release()
  await expect(picture(page, 7)).toBeVisible()
  await expect(picture(page, 5)).toHaveCount(0)
  assert.equal(requests.filter(r => r.scope === 'all').length, 2)
})
