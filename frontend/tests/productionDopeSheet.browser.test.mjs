// The dope sheet in the real video editor: keys dragged along time, picked in
// a box and moved together, deleted, added at the playhead, eased, undone,
// kept across a reload, and the picture at the moved time following the new
// keys. The real backend lays out and draws the title; a fake server hands the
// editor that timeline with the hand's keyframes written over it, as the
// program does (a property's keys from the hand replace the program's). With
// PRODUCTION_SHOTS_DIR set it keeps screenshots of the sheet.
import assert from 'node:assert/strict'
import test from 'node:test'
import { execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const backend = fileURLToPath(new URL('../../backend', import.meta.url))
const scratch = mkdtempSync(join(tmpdir(), 'production-dope-'))

const PROGRAM = `@production(width=640, height=360, fps=24, background="#101014")
def build(p):
    a = p.card("night", dur=4, color="#1B1430")
    p.text("title", "Night market", over=a, style="title", size=90, enter="pop", exit="fade",
           motion={"rotation": [(0, -8), (1.5, 0, "overshoot")]})
    b = p.card("day", dur=3, color="#2E4A3A", transition=("dissolve", 0.4))
    p.text("name", "Maya Okafor", over=b, look="lower_third", enter={"kind": "slide", "from": "left"})
`
const python = `
import asyncio, json, os
from productions.runner import run_program
from productions import frames

async def main():
    tl = await run_program(program_source=os.environ['PROGRAM'], slots={}, edits=None)
    frames.use_renderer(frames.Renderer(frames.Store(frames.cache_dir()), workers=2))
    r = frames.renderer()
    r.wait(list(dict.fromkeys(j.key for j in frames.plan_timeline(tl))), 120)
    print(json.dumps({"timeline": tl, "frames": str(r.store.root)}))

asyncio.run(main())
`
let fixture
try {
  const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
  fixture = JSON.parse(execFileSync(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], {
    cwd: backend, env: { ...process.env, STIMMA_CACHE_DIR: scratch, PROGRAM }, encoding: 'utf8', timeout: 180_000,
  }))
} catch (error) { rmSync(scratch, { recursive: true, force: true }); throw error }
test.after(() => rmSync(scratch, { recursive: true, force: true }))

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionDopeSheetTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const program = fixture.timeline
const allKeys = program.tracks.find(t => t.id === 'text').items.flatMap(it => [...(it.frames.low || []), ...it.frames.full])
const framePath = key => join(fixture.frames, key.slice(0, 2), `${key}.png`)

/** The program's timeline with the hand's edits over it, as the server builds it: a property's hand keys replace its keys. */
function timelineFor(edits) {
  const doc = JSON.parse(JSON.stringify(program))
  for (const it of doc.tracks.flatMap(t => t.items)) {
    const ov = edits?.overrides?.[it.id]
    if (!ov) continue
    it.ov = ov
    const keys = ov.motion?.keys || {}
    if (Object.keys(keys).length) it.motion = it.motion || { keys: {} }
    for (const [prop, list] of Object.entries(keys)) {
      if (list.length) it.motion.keys[prop] = list
      else delete it.motion.keys[prop]
    }
  }
  return doc
}

// The player's easing (frontend/src/production/motion.ts), for the opacity the picture should have.
function ease(name, p) {
  p = Math.min(1, Math.max(0, p))
  if (name === 'linear') return p
  if (name === 'in') return p ** 3
  if (name === 'out') return 1 - (1 - p) ** 3
  if (name === 'snappy') return 1 - (1 - p) ** 5
  if (name === 'overshoot') { const q = p - 1; return 1 + 2.70158 * q ** 3 + 1.70158 * q * q }
  return p < 0.5 ? 4 * p ** 3 : 1 - (-2 * p + 2) ** 3 / 2
}
function valueAt(keys, t, dur) {
  const ks = keys.map(k => [k[0] >= 0 ? k[0] : Math.max(0, dur + k[0]), k[1], k[2]]).sort((a, b) => a[0] - b[0])
  if (t <= ks[0][0]) return ks[0][1]
  for (let i = 0; i + 1 < ks.length; i++) if (t < ks[i + 1][0]) return ks[i][1] + (ks[i + 1][1] - ks[i][1]) * ease(ks[i + 1][2], (t - ks[i][0]) / (ks[i + 1][0] - ks[i][0]))
  return ks.at(-1)[1]
}

async function open(page, width, height) {
  await page.goto('http://production-dope.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  await expect(page.getByTestId('production-stage')).toBeVisible()
  await page.getByTestId('production-edit').click()
  await expect(page.locator('[data-item="title"]')).toBeVisible()
}

async function boot(t, { width = 1180, height = 760, touch = false } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: width + 40, height: height + 40 }, colorScheme: 'dark', hasTouch: touch })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const calls = { timeline: [], puts: [], delay: 0 }
  const saved = { edits: null }
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    if (/^\/api\/productions\/media\/\d+\/timeline$/.test(path)) {
      const edits = request.postDataJSON().edits
      calls.timeline.push(edits)
      if (calls.delay) await new Promise(resolve => setTimeout(resolve, calls.delay))
      return route.fulfill({ json: { ok: true, timeline: timelineFor(edits) } })
    }
    if (path === '/api/productions/frames/status') {
      const body = request.postDataJSON()
      const ready = allKeys.slice(body.since)
      return route.fulfill({ json: { known: true, ready, next: body.since + ready.length, total: allKeys.length, failed: [] } })
    }
    const frame = path.match(/^\/api\/productions\/frame\/([0-9a-f]{32})\.png$/)
    if (frame) return route.fulfill({ contentType: 'image/png', body: readFileSync(framePath(frame[1])) })
    if (path === '/api/productions/assets/1/draft') {
      if (method === 'PUT') { saved.edits = request.postDataJSON().edits; calls.puts.push(saved.edits) }
      return route.fulfill({ json: method === 'GET' ? { edits: saved.edits || { overrides: {}, takes: {}, params: {} } } : {} })
    }
    if (/^\/api\/productions\/media\/\d+\/program$/.test(path)) return route.fulfill({ json: { filename: 'video.py', source: PROGRAM } })
    if (/^\/api\/productions\/media\/\d+\/frames$/.test(path)) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' })
    if (path.endsWith('/markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await open(page, width, height)
  return { page, calls, saved, reopen: () => open(page, width, height) }
}

const KEY = (prop, i, id = 'title') => `[data-key="${id}|${prop}|${i}"]`
const lastKeys = (calls, prop, id = 'title') => calls.timeline.at(-1)?.overrides?.[id]?.motion?.keys?.[prop]

async function centerOf(page, selector) {
  const b = await page.locator(selector).boundingBox()
  return { x: b.x + b.width / 2, y: b.y + b.height / 2 }
}

async function drag(page, from, dx, { dy = 0, steps = 8, alt = false } = {}) {
  await page.mouse.move(from.x, from.y)
  if (alt) await page.keyboard.down('Alt')
  await page.mouse.down()
  for (let i = 1; i <= steps; i++) await page.mouse.move(from.x + (dx * i) / steps, from.y + (dy * i) / steps)
  await page.mouse.up()
  if (alt) await page.keyboard.up('Alt')
}

/** The title's picture on the stage: its opacity, as the player composites it. */
async function titleOpacity(page) {
  const key = program.tracks.find(t => t.id === 'text').items.find(i => i.id === 'title').frames.full[0]
  return page.evaluate(key => {
    const img = [...document.querySelectorAll('[data-testid="production-viewer"] img')].find(i => i.src.includes(key))
    return img ? Number(getComputedStyle(img.parentElement).opacity) : null
  }, key)
}

/** The strip fits its room again once the sheet's labels take some of it: wait until the keys stop moving. */
async function settled(page, selector) {
  let last = null
  await expect.poll(async () => {
    const b = await page.locator(selector).boundingBox()
    const same = last && b && Math.abs(b.x - last.x) < 0.01
    last = b
    return same
  }, { intervals: [100] }).toBe(true)
}

async function goToFrame(page, k) {
  await page.keyboard.press('Home')
  for (let i = 0; i < k; i++) await page.keyboard.press('ArrowRight')
}

test('keys on the dope sheet: drag, box, delete, add, ease, undo, reload, and the picture follows', { timeout: 180000 }, async t => {
  const { page, calls, saved, reopen } = await boot(t)
  const title = program.tracks.find(tr => tr.id === 'text').items.find(i => i.id === 'title')
  assert.deepEqual(Object.keys(title.motion.keys).sort(), ['opacity', 'rotation', 'scale'])
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-keyframes').click()
  const sheet = page.getByTestId('production-dope-sheet')
  // A row for the item and one per property with keys; the pop's and the fade's keys are there too.
  await expect(sheet.locator('[data-sheet-row]')).toHaveCount(4)
  await expect(page.getByTestId('production-dope-labels')).toContainText('Opacity')
  await expect(sheet.locator('[data-key^="title|opacity|"]')).toHaveCount(4)
  await settled(page, KEY('opacity', 1))
  if (SHOTS) {
    mkdirSync(SHOTS, { recursive: true })
    await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-editor.png') })
  }

  // Drag the fade-in's end later: snapped to a frame, the other keys untouched.
  const pps = await page.evaluate(() => {
    const a = document.querySelector('[data-key="title|opacity|0"]').getBoundingClientRect()
    const b = document.querySelector('[data-key="title|opacity|1"]').getBoundingClientRect()
    return (b.x - a.x) / 0.5
  })
  const before = calls.timeline.length
  await drag(page, await centerOf(page, KEY('opacity', 1)), pps * 0.4)
  await expect.poll(() => calls.timeline.length).toBe(before + 1)
  const moved = lastKeys(calls, 'opacity')
  assert.ok(Math.abs(moved[1][0] - 0.9) < 1 / 24 + 1e-6, JSON.stringify(moved))
  assert.ok(Math.abs(moved[1][0] * 24 - Math.round(moved[1][0] * 24)) < 1e-3, 'on a frame')
  assert.deepEqual([moved[0], moved[2], moved[3]], [title.motion.keys.opacity[0], title.motion.keys.opacity[2], title.motion.keys.opacity[3]])
  assert.equal(lastKeys(calls, 'scale'), undefined)
  // Held with Alt, it goes where it is put, off the frames.
  await drag(page, await centerOf(page, KEY('opacity', 1)), pps * 0.113, { alt: true, steps: 4 })
  await expect.poll(() => calls.timeline.length).toBe(before + 2)
  const free = lastKeys(calls, 'opacity')[1][0]
  assert.ok(Math.abs(free * 24 - Math.round(free * 24)) > 1e-3, `free: ${free}`)
  await page.keyboard.press('Control+z')
  await expect.poll(() => lastKeys(calls, 'opacity')?.[1][0]).toBe(moved[1][0])

  // The picture at the moved time follows: halfway through the old fade-in it is not all there yet.
  await goToFrame(page, 12)
  const want = valueAt(moved, 0.5, title.duration)
  await expect.poll(() => titleOpacity(page)).toBeCloseTo(want, 2)
  assert.ok(want < 0.99, `${want}`)
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-moved.png') })

  // A box over the scale row's keys picks both; dragging one moves both, in one step.
  const s0 = await centerOf(page, KEY('scale', 0))
  const s1 = await centerOf(page, KEY('scale', 1))
  await drag(page, { x: s1.x + 24, y: s1.y - 7 }, s0.x - s1.x - 34, { dy: 14, steps: 6 })
  await expect(sheet.locator(`${KEY('scale', 0)}[aria-pressed="true"]`)).toBeVisible()
  await expect(sheet.locator(`${KEY('scale', 1)}[aria-pressed="true"]`)).toBeVisible()
  await expect(sheet.locator(`${KEY('opacity', 0)}[aria-pressed="true"]`)).toHaveCount(0)
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-box.png') })
  const steps = calls.timeline.length
  await drag(page, await centerOf(page, KEY('scale', 1)), pps * 0.5)
  await expect.poll(() => calls.timeline.length).toBe(steps + 1)
  const scale = lastKeys(calls, 'scale')
  assert.ok(scale[0][0] > 0.4 && Math.abs(scale[1][0] - scale[0][0] - 0.5) < 1e-3, JSON.stringify(scale))
  // One undo puts both back.
  await page.keyboard.press('Control+z')
  await expect.poll(() => lastKeys(calls, 'scale') === undefined || lastKeys(calls, 'scale')[0][0] === 0).toBe(true)

  // Delete takes the picked key out.
  await page.locator(KEY('opacity', 3)).click()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(3)
  await expect(sheet.locator('[data-key^="title|opacity|"]')).toHaveCount(3)

  // A key at the playhead: on a property with none yet, from the item's +.
  await goToFrame(page, 48)
  await page.locator('[data-add-key="title"]').click()
  await page.locator('[data-escape-layer]').getByText('Blur', { exact: true }).click()
  await expect.poll(() => lastKeys(calls, 'blur')).toEqual([[2, 0, 'smooth']])
  await expect(sheet.locator('[data-sheet-row="title:blur"]')).toBeVisible()
  // A double-click on a row adds one there, at the value it has there.
  const rot = await page.locator('[data-sheet-row="title:rotation"]').boundingBox()
  const r0 = await centerOf(page, KEY('rotation', 0))
  await page.mouse.dblclick(r0.x + pps * 0.75, rot.y + rot.height / 2)
  await expect.poll(() => lastKeys(calls, 'rotation')?.length).toBe(3)
  const added = lastKeys(calls, 'rotation')[2]
  // On a frame, at the value the turn has there (on its way in, overshooting).
  assert.ok(Math.abs(added[0] * 24 - Math.round(added[0] * 24)) < 1e-3 && Math.abs(added[0] - 0.75) < 1.5 / 24, JSON.stringify(added))
  assert.ok(Math.abs(added[1] - valueAt(title.motion.keys.rotation, added[0], title.duration)) < 1e-3, JSON.stringify(added))

  // How a key gets there, from its menu.
  await page.locator(KEY('scale', 1)).click({ button: 'right' })
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-menu.png') })
  await page.locator('[data-escape-layer]').getByText('Snappy', { exact: true }).click()
  await expect.poll(() => lastKeys(calls, 'scale')?.[1][2]).toBe('snappy')
  // And back, one step.
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastKeys(calls, 'scale')?.[1]?.[2] ?? 'overshoot').toBe('overshoot')

  // The Motion panel shows the same keys.
  await page.locator(KEY('opacity', 1)).click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const motion = page.getByTestId('production-motion')
  await expect(motion.locator('[data-prop="opacity"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(motion.locator('[data-key]')).toHaveCount(3)
  await expect(motion.locator('[data-key="1"]')).toHaveAttribute('data-picked', 'true')

  // Kept: once the draft is stored, a fresh editor shows the keys where they were left.
  await expect.poll(() => saved.edits?.overrides?.title?.motion?.keys?.opacity?.[1]?.[0]).toBe(moved[1][0])
  await expect.poll(() => saved.edits?.overrides?.title?.motion?.keys?.rotation?.length).toBe(3)
  await reopen()
  await page.locator('[data-item="title"]').click()
  if (!(await page.getByTestId('production-dope-sheet').isVisible())) await page.getByTestId('production-keyframes').click()
  await expect(page.locator('[data-key^="title|opacity|"]')).toHaveCount(3)
  await expect(page.locator('[data-key^="title|rotation|"]')).toHaveCount(3)
  await expect(page.locator(KEY('opacity', 1))).toHaveAttribute('data-at', (title.start + moved[1][0]).toFixed(4))
  await goToFrame(page, 12)
  await expect.poll(() => titleOpacity(page)).toBeCloseTo(want, 2)
})

test('the dope sheet at a phone width, keys dragged by touch', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { width: 400, height: 760, touch: true })
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-keyframes').click()
  const sheet = page.getByTestId('production-dope-sheet')
  await expect(sheet.locator('[data-sheet-row]')).toHaveCount(4)
  await settled(page, KEY('scale', 1))
  // Nothing runs off the side of the page.
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1))
  const a = await centerOf(page, KEY('scale', 0))
  const b = await centerOf(page, KEY('scale', 1))
  const pps = (b.x - a.x) / 0.5
  const before = calls.timeline.length
  // A finger on a key drags it.
  await page.evaluate(({ sel, x, y, dx }) => {
    const el = document.querySelector(sel)
    const ev = (type, cx) => el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, pointerId: 7, pointerType: 'touch', isPrimary: true, button: type === 'pointermove' ? -1 : 0, buttons: type === 'pointerup' ? 0 : 1, clientX: cx, clientY: y }))
    ev('pointerdown', x)
    for (let i = 1; i <= 6; i++) ev('pointermove', x + (dx * i) / 6)
    ev('pointerup', x + dx)
  }, { sel: KEY('scale', 1), x: b.x, y: b.y, dx: pps * 0.5 })
  await expect.poll(() => calls.timeline.length).toBe(before + 1)
  const scale = lastKeys(calls, 'scale')
  assert.ok(Math.abs(scale[1][0] - 1) < 1 / 24 + 1e-6, JSON.stringify(scale))
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-phone.png') })
})

/** A finger on an element: down, then (optionally) moved, then up after `holdMs`. */
async function touch(page, selector, { dx = 0, holdMs = 0, up = true } = {}) {
  await page.evaluate(async ({ selector, dx, holdMs, up }) => {
    const el = document.querySelector(selector)
    const b = el.getBoundingClientRect()
    const x = b.x + b.width / 2
    const y = b.y + b.height / 2
    const ev = (type, cx) => el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, pointerId: 9, pointerType: 'touch', isPrimary: true, button: type === 'pointermove' ? -1 : 0, buttons: type === 'pointerup' ? 0 : 1, clientX: cx, clientY: y }))
    ev('pointerdown', x)
    for (let i = 1; i <= (dx ? 6 : 0); i++) ev('pointermove', x + (dx * i) / 6)
    if (holdMs) await new Promise(resolve => setTimeout(resolve, holdMs))
    if (up) ev('pointerup', x + dx)
  }, { selector, dx, holdMs, up })
}

test('held Delete, long-press, picks that follow their keys, and the panel on the picked key', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { height: 520 })
  const sheet = page.getByTestId('production-dope-sheet')
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-keyframes').click()
  await settled(page, KEY('opacity', 1))
  const hidden = () => Object.entries(calls.timeline.at(-1)?.overrides || {}).filter(([, o]) => o.hidden).map(([id]) => id)

  // Delete held down takes the picked key and never the item.
  await page.locator(KEY('opacity', 3)).click()
  for (let i = 0; i < 4; i++) await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(3)
  await page.waitForTimeout(300)
  assert.deepEqual(hidden(), [])
  await expect(page.locator('[data-item="title"]')).toBeVisible()

  // Long-press on a key opens its menu.
  await touch(page, KEY('scale', 1), { holdMs: 700 })
  const menu = page.locator('[data-escape-layer]')
  await expect(menu.getByText('Snappy', { exact: true })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)

  // An easing chosen right after a drag, before the video is back, keeps the drag.
  calls.delay = 800
  const pps = await page.evaluate(() => {
    const a = document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect()
    const b = document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect()
    return (b.x - a.x) / 0.5
  })
  await drag(page, await centerOf(page, KEY('scale', 1)), pps * 0.5)
  await page.locator(KEY('scale', 1)).click({ button: 'right' })
  await menu.getByText('Snappy', { exact: true }).click()
  await expect.poll(() => JSON.stringify(lastKeys(calls, 'scale')?.[1])).toBe(JSON.stringify([1, 1, 'snappy']))
  calls.delay = 0

  // A key added in the Motion panel sorts its list; the picked key is still the one Delete takes.
  await page.locator(KEY('opacity', 2)).click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const motion = page.getByTestId('production-motion')
  await expect(motion.locator('[data-prop="opacity"]')).toHaveAttribute('aria-pressed', 'true')
  const picked = lastKeys(calls, 'opacity')?.[2] ?? title0().motion.keys.opacity[2]
  await goToFrame(page, 4)
  await motion.getByTestId('production-add-key').click()
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(4)
  await page.mouse.move(10, 10)
  await sheet.hover()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(3)
  assert.ok(!lastKeys(calls, 'opacity').some(k => JSON.stringify(k) === JSON.stringify(picked)), JSON.stringify(lastKeys(calls, 'opacity')))

  // The panel opens on the picked key's property.
  await page.locator(KEY('rotation', 1)).click()
  await expect(motion.locator('[data-prop="rotation"]')).toHaveAttribute('aria-pressed', 'true')

  // Two items picked: a key of the second makes it the one in the panel, and both stay picked.
  await page.locator('[data-item="name"]').click({ modifiers: ['Control'] })
  await expect(sheet.locator('[data-key^="name|"]').first()).toBeVisible()
  await sheet.locator('[data-key^="name|x|"]').first().click()
  // The panel is the second item's: across, with its slide's two keys (the first item has none there).
  await expect(motion.locator('[data-prop="x"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(motion.locator('[data-key]')).toHaveCount(2)
  await expect(motion.locator('[data-key="0"]')).toHaveAttribute('data-picked', 'true')
  await expect(page.locator('[data-item="title"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator('[data-item="name"]')).toHaveAttribute('aria-pressed', 'true')

  // Rows past their room scroll, labels and rows together.
  const box = await sheet.evaluate(el => ({ client: el.clientHeight, scroll: el.scrollHeight }))
  assert.ok(box.client <= Math.round(520 * 0.3) + 1 && box.scroll > box.client, JSON.stringify(box))
  await sheet.evaluate(el => { el.scrollTop = el.scrollHeight })
  const top = box.scroll - box.client
  await expect.poll(() => page.getByTestId('production-dope-labels').evaluate(el => el.scrollTop)).toBe(top)
  // The wheel over the labels scrolls both back.
  await page.getByTestId('production-dope-labels').hover()
  await page.mouse.wheel(0, -200)
  await expect.poll(() => sheet.evaluate(el => el.scrollTop)).toBe(0)
  await expect.poll(() => page.getByTestId('production-dope-labels').evaluate(el => el.scrollTop)).toBe(0)
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-two-items.png') })

  // A key of the item taken out of the group is no longer picked: Delete leaves it.
  const nameX = lastKeys(calls, 'x', 'name')
  await page.locator('[data-item="name"]').click({ modifiers: ['Control'] })
  await expect(sheet.locator('[data-key^="name|"]')).toHaveCount(0)
  await sheet.hover()
  await page.keyboard.press('Delete')
  await page.waitForTimeout(300)
  assert.deepEqual(lastKeys(calls, 'x', 'name'), nameX)
})

const title0 = () => program.tracks.find(tr => tr.id === 'text').items.find(i => i.id === 'title')
