// The controls form of a Scalable Image against mocked routes: a change
// renders a preview, a replaced preview (409) is quiet, the draft is kept,
// and saving makes one revision from the changed values.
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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/scalableControls.ts', import.meta.url)), name: 'ScalableControlsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64')

const wait = ms => new Promise(done => setTimeout(done, ms))

// `previewTiming(body)` answers { delayMs, renderMs } for a preview; a save
// answers after `saveDelayMs`.
async function boot(t, { library = [], media = 7, previewTiming = () => ({}), saveDelayMs = 0 } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 900, height: 700 } })
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  const previews = []
  const revisions = []
  let refuseNextPreview = false
  await page.route('**/*', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (/^\/api\/media\/\d+\/scalable-preview$/.test(path)) {
      const body = request.postDataJSON()
      previews.push(body)
      if (refuseNextPreview) {
        refuseNextPreview = false
        return route.fulfill({ status: 409, json: { detail: 'Replaced by a newer preview' } })
      }
      const { delayMs = 0, renderMs = 80 } = previewTiming(body)
      return wait(delayMs).then(() => route.fulfill({ contentType: 'image/png', headers: { 'X-Render-Ms': String(renderMs) }, body: PNG }))
    }
    if (/^\/api\/media\/\d+\/scalable-revision$/.test(path)) {
      revisions.push(request.postDataJSON())
      return wait(saveDelayMs).then(() => route.fulfill({ json: { asset_id: 40, revision_id: 9, media_id: 18, revision_number: 3, note: 'Halftone 14 → 41' } }))
    }
    if (path === '/api/palettes/library') return route.fulfill({ json: { palettes: library } })
    return route.fulfill({ json: {} })
  })
  // Opens the form on one version, as a fresh load of the app.
  const open = async mediaId => {
    await page.goto(`http://scalable-controls.test/?media=${mediaId}`)
    for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  }
  await open(media)
  const storedDraft = () => page.evaluate(() => {
    const key = Object.keys(localStorage).find(name => name.endsWith('_scalable_40_controls_draft'))
    return key ? JSON.parse(localStorage.getItem(key)) : null
  })
  const slide = value => page.getByRole('slider', { name: 'Halftone' }).evaluate((input, to) => {
    input.value = String(to)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  }, value)
  return { page, previews, revisions, storedDraft, slide, open, refuse: () => { refuseNextPreview = true } }
}

test('a change previews, is kept as a draft, and saves as one version', { timeout: 30000 }, async t => {
  const { page, previews, revisions, storedDraft, slide, refuse } = await boot(t)
  const form = page.getByTestId('scalable-controls')
  await expect(form).toBeVisible()
  await expect(form.getByTestId('controls-save')).toHaveCount(0)

  // A preview replaced by a newer one on the server says nothing.
  refuse()
  await slide(40)
  await expect.poll(() => previews.length).toBe(1)
  // Only what changed: the server lays it over the version's own props.
  assert.deepEqual(previews[0], { props: { halftone: 40 }, long_edge: 1400 })
  await expect(form.getByRole('alert')).toHaveCount(0)

  await slide(41)
  await expect.poll(() => previews.length).toBe(2)
  assert.equal(previews[1].props.halftone, 41)
  await expect(page.getByTestId('preview')).toBeVisible()
  await expect(form.getByRole('alert')).toHaveCount(0)

  // The draft is a workspace document, belonging to the version it started from.
  await expect.poll(storedDraft).toEqual({ media_id: 7, props: { halftone: 41 }, palette: null })

  await form.getByTestId('controls-save').click()
  await expect.poll(() => revisions.length).toBe(1)
  assert.deepEqual(revisions[0], {
    props: { halftone: 41 },
    note: 'Halftone 14 → 41',
    as_new_asset: false,
    palette: null,
    chat_id: 5,
  })
  await expect.poll(() => page.evaluate(() => window.controls.saved.length)).toBe(1)
  await expect(form.getByTestId('controls-save')).toHaveCount(0)
  await expect.poll(storedDraft).toBe(null)
})

test('undo back to the saved values drops the draft', { timeout: 30000 }, async t => {
  const { page, storedDraft, slide } = await boot(t)
  await slide(30)
  await expect.poll(storedDraft).toEqual({ media_id: 7, props: { halftone: 30 }, palette: null })
  await page.getByTestId('controls-undo').click()
  await expect(page.getByTestId('controls-save')).toHaveCount(0)
  await expect.poll(storedDraft).toBe(null)
})

test('a touch slider keeps a thin track inside its 44px target, changed or not', { timeout: 30000 }, async t => {
  const { page, slide } = await boot(t)
  await page.evaluate(() => { document.documentElement.dataset.pointer = 'coarse' })
  const slider = page.getByRole('slider', { name: 'Halftone' })
  const clip = () => slider.evaluate(input => getComputedStyle(input).backgroundClip)
  assert.equal(await clip(), 'content-box')
  await slide(30)
  assert.equal(await clip(), 'content-box')
})

test("the image's own palettes set every color at once; no library means no Library tab", { timeout: 30000 }, async t => {
  const { page, previews } = await boot(t)
  await page.getByTestId('control-palette').click()
  await page.getByTestId('control-palette-menu').getByRole('option', { name: 'Night' }).click()
  await expect.poll(() => previews.at(-1)?.props).toEqual({ paper: '#101010', ink: '#fafafa' })
  await expect(page.getByTestId('control-palette')).toContainText('Night')
  // The menu stays open for trying one after another; Escape closes it.
  await page.keyboard.press('Escape')
  await expect(page.getByTestId('control-palette-menu')).toHaveCount(0)

  await page.getByTestId('control-palette').click()
  await page.getByTestId('control-palette-browse').click()
  const browser = page.getByTestId('control-palette-browser')
  await expect(browser).toBeVisible()
  await expect(browser.getByRole('radio', { name: 'Library' })).toHaveCount(0)
  await expect(browser.getByRole('radio', { name: 'Yours' })).toHaveAttribute('aria-checked', 'true')
  await browser.getByTestId('control-palette-keep').click()
  await expect(browser.getByRole('button', { name: 'Saved colors' })).toHaveCount(1)
  const kept = await page.evaluate(() => {
    const key = Object.keys(localStorage).find(name => name.endsWith('_scalable_palettes_kept'))
    return JSON.parse(localStorage.getItem(key))
  })
  assert.equal(kept.length, 1)
  assert.deepEqual(kept[0].colors, ['#101010', '#fafafa'])
})

test('a save on its way holds the controls still and is shared with an export', { timeout: 30000 }, async t => {
  const { page, previews, revisions, storedDraft, slide } = await boot(t, { saveDelayMs: 800 })
  await slide(30)
  await expect.poll(storedDraft).toEqual({ media_id: 7, props: { halftone: 30 }, palette: null })
  await page.getByTestId('controls-save').click()
  await expect.poll(() => revisions.length).toBe(1)
  await expect(page.getByTestId('controls-list')).toHaveAttribute('inert', '')
  // A change made now would be lost with the saved draft: it is not taken.
  const seen = previews.length
  await slide(50)
  // An export asks for a save while this one is on its way: it gets this one's version.
  const exported = await page.evaluate(() => window.controls.save())
  assert.equal(exported.media_id, 18)
  assert.equal(revisions.length, 1)
  await expect.poll(() => page.evaluate(() => window.controls.saved.length)).toBe(1)
  await expect.poll(storedDraft).toBe(null)
  assert.equal(previews.length, seen)
  await expect(page.getByTestId('controls-list')).not.toHaveAttribute('inert', '')
})

test("a draft left on an older version comes back after the newest was opened first", { timeout: 30000 }, async t => {
  const { page, storedDraft, slide, open } = await boot(t)
  await slide(30)
  await expect.poll(storedDraft).toEqual({ media_id: 7, props: { halftone: 30 }, palette: null })
  // Reloaded on the newest version: the older version's draft is not this one's.
  await open(8)
  await expect(page.getByTestId('scalable-controls')).toBeVisible()
  await expect(page.getByTestId('controls-save')).toHaveCount(0)
  await page.evaluate(() => window.controls.show(7))
  await expect(page.getByTestId('controls-save')).toBeVisible()
  await expect(page.getByRole('slider', { name: 'Halftone' })).toHaveValue('30')
})

test('the value a slow program comes to rest on is drawn sharp', { timeout: 30000 }, async t => {
  // Slow at any size: nothing renders until a control rests, then a small
  // frame first. This one is slow to come back.
  const { page, previews, slide } = await boot(t, {
    media: 9,
    previewTiming: body => (body.long_edge === 350 ? { delayMs: 1500, renderMs: 1000 } : { renderMs: 15000 }),
  })
  await slide(30)
  await expect.poll(() => previews.length).toBe(1)
  assert.deepEqual(previews[0], { props: { halftone: 30 }, long_edge: 350 })
  // Moved again, and at rest, while the small frame of 30 is still out.
  await slide(31)
  await expect.poll(() => previews.at(-1), { timeout: 8000 }).toEqual({ props: { halftone: 31 }, long_edge: 1400 })
  await expect(page.getByTestId('preview')).toBeVisible()
})
