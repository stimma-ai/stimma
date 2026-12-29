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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/contactSheetNew.ts', import.meta.url)), name: 'ContactSheetNewTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const sheetHtml = ids => `<stimma-media-group id="g" layout="rows">${ids.map(n => `<stimma-media id="t${n}" ref="media:${n}" caption="Picture ${n}"></stimma-media>`).join('')}</stimma-media-group>`

test('new marks stay put while you look, clear when opened or on the next visit', { timeout: 30000 }, async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1000, height: 1000 } })
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
    if (url.pathname.includes('thumbnail')) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="200"><rect width="300" height="200" fill="teal"/></svg>' })
    if (url.pathname.includes('markers')) return route.fulfill({ json: [] })
    // Version 51 is the agent's next version of the same sheet, with one more picture.
    const version = ['/50', '/51'].find(v => url.pathname.includes(v))
    if (version) {
      const ids = version === '/51' ? [1, 2, 3, 4] : [1, 2, 3]
      return route.fulfill({ json: { type: 'contact_sheet', version: 1, title: 'New', asset_id: 77, html: sheetHtml(ids),
        members: Object.fromEntries(ids.map(id => [id, { media_id: id, asset_id: null, file_hash: `h${id}`, file_path: null, file_format: 'png', width: 300, height: 200, duration: null, has_alpha: false }])) } })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('http://sheet-new.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })

  const dot = id => page.locator(`[data-kid="${id}"] [role="button"] [title="New"]`)
  const captionX = id => page.locator(`[data-kid="${id}"] figcaption`).getByText(`Picture ${id.slice(1)}`).evaluate(el => el.getBoundingClientRect().left)
  await expect(dot('t2')).toBeVisible()
  await expect(dot('t3')).toBeVisible()
  await expect(dot('t1')).toHaveCount(0)
  // The mark sits on the picture, never in the caption line.
  assert.equal(await page.locator('figcaption [title="New"]').count(), 0)
  const before = await captionX('t2')

  // Well past the on-screen dwell: nothing fades while you look.
  await page.waitForTimeout(2500)
  await expect(dot('t2')).toBeVisible()
  await expect(dot('t3')).toBeVisible()

  // Opening a picture is seeing it.
  await page.locator('[data-kid="t2"] [role="button"]').click()
  assert.deepEqual(await page.evaluate(() => window.sheetTest.opened), [2])
  await expect(dot('t2')).toHaveCount(0)
  await expect(dot('t3')).toBeVisible()
  assert.equal(await captionX('t2'), before, 'the caption does not move when the mark goes')

  // A new version arriving while you look keeps the marks you haven't opened,
  // and drops the selection, whose tile ids may now name other pictures.
  const ring = id => page.locator(`[data-kid="${id}"] .ring-selection`)
  await page.locator('[data-kid="t3"] [role="button"]').click({ modifiers: ['Control'] })
  await expect(ring('t3')).toHaveCount(1)
  await page.evaluate(() => window.sheetTest.revise())
  await expect(ring('t3')).toHaveCount(0)
  await expect(dot('t4')).toBeVisible()
  await expect(dot('t3')).toBeVisible()
  await expect(dot('t2')).toHaveCount(0)

  // Next visit: what was on screen is no longer new.
  await page.evaluate(() => window.sheetTest.leave())
  await page.evaluate(() => window.sheetTest.back())
  await expect(page.locator('[data-kid="t3"] [role="button"]')).toBeVisible()
  await expect(dot('t3')).toHaveCount(0)
  await expect(dot('t2')).toHaveCount(0)
})
