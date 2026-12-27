// A video built from clips in the slideshow: its controls are in the side
// panel, changes play live, and no step offers a tool page that isn't there.
import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionSlideshow.ts', import.meta.url)), name: 'ProductionSlideshowTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const video = (id, tool_id = 'video_program') => ({
  id, media_id: id, asset_id: 1, revision_id: id, file_format: 'mp4', file_hash: `video-${id}`, width: 320, height: 180, duration: 2,
  sidecars: tool_id === 'video_program' ? [{ format: 'production.source', status: 'available' }] : [],
  generation_metadata: JSON.stringify({ version: 3, source: 'stimma', task_type: tool_id === 'video_program' ? tool_id : 'image-to-video', tool_id, parameters: { pace: 1 } }),
})

function timeline({ pace = 1, music = true } = {}) {
  const duration = 2 * pace
  return {
    width: 320, height: 180, fps: 24, background: '#000000', duration, slots: {}, removed: [], warnings: [], orphans: [],
    params: [{ name: 'pace', kind: 'number', label: 'Pace', default: 1, value: pace, min: 0.5, max: 2, step: 0.05 },
      { name: 'music', kind: 'toggle', label: 'Music', default: true, value: music }],
    order: { program: ['card'], hand: false },
    tracks: [{ id: 'V1', kind: 'video', items: [{ id: 'card', label: 'Card', kind: 'card', color: '#2060a0', start: 0, duration, track: 'V1',
      transition: { kind: 'cut', duration: 0 }, out: null, ov: {}, edited: [], base: {} }] }],
  }
}

async function open(t, { items = [video(100)], draft = null, saving = null, viewport = { width: 1280, height: 760 } } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport, colorScheme: 'dark' })
  page.setDefaultTimeout(8000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  const calls = { edits: [], revisions: [] }
  let head = items[0]
  await page.route('**/*', async route => {
    const request = route.request()
    const { pathname: path } = new URL(request.url())
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    if (path.endsWith('/timeline')) {
      const { edits } = request.postDataJSON()
      calls.edits.push(edits)
      return route.fulfill({ json: { ok: true, timeline: timeline(edits.params) } })
    }
    if (path.endsWith('/draft')) return route.fulfill({ json: { edits: request.method() === 'GET' ? draft : null } })
    if (path.endsWith('/revision')) {
      calls.revisions.push(request.postDataJSON())
      await saving
      head = video(101)
      return route.fulfill({ json: { asset_id: 1, revision_id: 101, media_id: 101, revision_number: 2 } })
    }
    if (path.includes('/provider-tool/')) return route.fulfill({ status: 404, json: { detail: 'Provider tool not found' } })
    if (path.endsWith('/assets/item/1/browser')) return route.fulfill({ json: head })
    return route.fulfill({ json: [] })
  })
  await page.goto('http://production-slideshow.test/')
  // No codecs in the test browser: the saved file only has to report itself loaded.
  await page.evaluate(list => {
    window.slideshowItems = list
    new MutationObserver(() => document.querySelectorAll('video:not([data-seen])').forEach(v => {
      v.dataset.seen = '1'
      setTimeout(() => v.dispatchEvent(new Event('loadedmetadata')), 50)
    })).observe(document, { childList: true, subtree: true })
  }, items)
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return { page, calls }
}

test('the controls work in the side panel: a change plays live, and saves as a version', async t => {
  const { page, calls } = await open(t)
  const panel = page.getByTestId('media-info-panel')
  const controls = panel.getByTestId('slideshow-production-controls')
  await expect(controls.getByText('Pace')).toBeVisible()
  // The saved file until something changes, and no link to a tool that isn't there.
  await expect(page.locator('video')).toHaveCount(1)
  await expect(page.getByTestId('production-viewer')).toHaveCount(0)
  await expect(page.getByTestId('use-step-settings')).toHaveCount(0)

  await controls.locator('[data-param="music"]').getByRole('switch').click()
  await expect.poll(() => calls.edits.at(-1)?.params?.music).toBe(false)
  await expect(page.getByTestId('production-viewer')).toBeVisible()
  await expect(page.locator('video')).toHaveCount(0)
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/slideshow-controls.png` })

  await controls.getByRole('button', { name: 'Undo' }).click()
  await expect(page.locator('video')).toHaveCount(1)
  await controls.getByRole('button', { name: 'Redo' }).click()
  await controls.getByTestId('slideshow-production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  assert.equal(calls.revisions[0].edits.params.music, false)
  await expect(page.getByTestId('production-viewer')).toHaveCount(0)
  await expect(page.locator('video[poster*="video-101"]')).toHaveCount(1)
  await expect(controls.getByText('Pace')).toBeVisible()
})

test('unsaved changes from the chat are there in the slideshow, and its transport drives them', async t => {
  const { page } = await open(t, { draft: { overrides: {}, takes: {}, params: { pace: 1.5 } } })
  await expect(page.getByTestId('production-viewer')).toBeVisible()
  await expect(page.getByText('/ 0:03.0')).toBeVisible()
  // It starts on its own, like every video here.
  const pause = page.getByTitle('Pause video')
  await pause.click()
  await expect(page.getByTitle('Play video')).toBeVisible()
  await page.getByTitle('Play video').click()
  await expect(pause).toBeVisible()
})

test('phones open the controls from the bar', async t => {
  const { page } = await open(t, { viewport: { width: 390, height: 844 } })
  await page.getByTestId('slideshow-controls-button').click()
  await expect(page.getByTestId('slideshow-controls-deck').getByText('Pace')).toBeVisible()
  await page.getByTestId('slideshow-controls-close').click()
  await expect(page.getByTestId('slideshow-controls-deck')).toHaveCount(0)
})

test('settings of a tool that is gone keep the picture on screen', async t => {
  const { page } = await open(t, { items: [video(100, 'acme:gone')] })
  await page.getByTestId('use-step-settings').click()
  await expect.poll(() => page.evaluate(() => window.slideshow.toasts())).toContain('That tool is no longer available')
  assert.equal(await page.evaluate(() => window.slideshow.path()), '/')
  await expect(page.locator('video')).toHaveCount(1)
})

test('a download asked for while a version saves waits for it', async t => {
  let finish
  const saving = new Promise(resolve => { finish = resolve })
  const { page, calls } = await open(t, { draft: { overrides: {}, takes: {}, params: { pace: 1.5 } }, saving })
  await page.getByTestId('slideshow-production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await page.getByTestId('media-info-panel').getByRole('button', { name: /download|export/i }).first().click()
  await page.waitForTimeout(300)
  // Nothing can change under the version being made.
  await expect(page.locator('[inert] [data-param="pace"]')).toHaveCount(1)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  finish()
  await expect(page.getByRole('dialog')).toBeVisible()
  assert.equal(calls.revisions.length, 1)
})

test('the live picture follows the volume, and undoing the last change lets it go', async t => {
  const { page } = await open(t)
  const controls = page.getByTestId('slideshow-production-controls')
  await page.evaluate(() => {
    window.contexts = []
    const Context = window.AudioContext
    window.AudioContext = class extends Context { constructor() { super(); window.contexts.push(this) } createGain() { const gain = super.createGain(); this.first ??= gain; return gain } }
  })
  await controls.locator('[data-param="music"]').getByRole('switch').click()
  await expect(page.getByTestId('production-viewer')).toBeVisible()
  await page.keyboard.press('m')
  await page.locator('button[title^="Mute/unmute"]').hover()
  await page.locator('.volume-slider-vertical').first().evaluate(input => { input.value = '0.3'; input.dispatchEvent(new Event('input', { bubbles: true })) })
  await expect.poll(() => page.evaluate(() => Math.round(window.contexts[0].first.gain.value * 100))).toBe(30)
  await controls.getByRole('button', { name: 'Undo' }).click()
  await expect(page.getByTestId('production-viewer')).toHaveCount(0)
  await expect.poll(() => page.evaluate(() => window.contexts.map(c => c.state))).toEqual(['closed'])
})
