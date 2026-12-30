// The dope sheet in the real video editor: keys dragged along time, picked in
// a box and moved together, deleted, added at the playhead, eased, undone,
// kept across a reload, and the picture at the moved time following the new
// keys. The real program lays out every edit and the real engine draws it, in a
// backend process that stays up for the whole file; only the routes are fakes. With
// PRODUCTION_SHOTS_DIR set it keeps screenshots of the sheet.
import assert from 'node:assert/strict'
import test from 'node:test'
import { spawn } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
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
// Many parts at once, and a template's words.
const MANY = `@production(width=640, height=360, fps=24, background="#101014")
def build(p):
    a = p.card("night", dur=4, color="#1B1430")
    p.text("title", "Night market", over=a, style="title", size=90, enter="pop", exit="fade",
           motion={"rotation": [(0, -8), (1.5, 0, "overshoot")]})
    p.lower_third("who", "Maya Okafor", "Head of Design", over=a, enter={"kind": "slide", "from": "left"})
    p.icon("star", "check", box=(0.7, 0.2, 0.15, 0.25), over=a, enter="pop")
    p.arrow("arrow", (0.32, 0.5), (0.63, 0.32), over=a, enter="fade")
    p.shape("square", "rounded", box=(0.13, 0.17, 0.12, 0.21), fill="#FF9977", over=a, enter="slide")
    b = p.card("open", dur=3, color="#2E4A3A")
    p.template("t", "title", over=b, title="Fresh every night", subtitle="Main Street")
`
const python = `
import asyncio, json, sys
from productions.runner import run_program
from productions import bundle, frames

SLOTS = {'line': {'kind': 'audio', 'takes': [{'id': 'v1', 'media_id': 9, 'media_hash': 'h9', 'label': 'Voice', 'marks': {}, 'duration': 2, 'has_audio': True, 'said': 'Look here now', 'sound': {'lufs': -18, 'from': 0.1, 'to': 1.9}}]}}

async def main():
    r = frames.Renderer(frames.Store(frames.cache_dir()), workers=2)
    frames.use_renderer(r)
    for line in sys.stdin:
        req = json.loads(line)
        tl = await run_program(program_source=req['program'], slots=SLOTS, edits=bundle.merged_edits(req['saved'], req['edits']))
        keys = list(dict.fromkeys(j.key for j in frames.plan_timeline(tl)))
        r.wait(keys, 120)
        print(json.dumps({"timeline": tl, "keys": keys, "frames": str(r.store.root)}), flush=True)

asyncio.run(main())
`
const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
const server = spawn(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], { cwd: backend, env: { ...process.env, STIMMA_CACHE_DIR: scratch }, stdio: ['pipe', 'pipe', 'inherit'] })
const answers = createInterface({ input: server.stdout })[Symbol.asyncIterator]()
let turn = Promise.resolve()
/** The program run with a draft over it, its frames drawn. */
function run(source, edits, saved = null) {
  const asked = turn.then(async () => {
    server.stdin.write(`${JSON.stringify({ program: source, edits, saved })}\n`)
    const { value, done } = await answers.next()
    if (done) throw new Error('the backend process ended')
    return JSON.parse(value)
  })
  turn = asked.catch(() => {})
  return asked
}
test.after(async () => {
  const gone = new Promise(resolve => server.once('exit', resolve))
  server.stdin.end()
  await gone
  rmSync(scratch, { recursive: true, force: true })
})
const fixture = await run(PROGRAM, null)

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionDopeSheetTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const program = fixture.timeline
const allKeys = [...fixture.keys]
const framePath = key => join(fixture.frames, key.slice(0, 2), `${key}.png`)

async function timelineFor(source, edits, saved) {
  const { timeline, keys } = await run(source, edits, saved)
  for (const key of keys) if (!allKeys.includes(key)) allKeys.push(key)
  return timeline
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

async function open(page, width, height, first) {
  await page.goto('http://production-dope.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  await expect(page.getByTestId('production-stage')).toBeVisible()
  await page.getByTestId('production-edit').click()
  await expect(page.locator(`[data-item="${first}"]`)).toBeVisible()
}

async function boot(t, { width = 1180, height = 760, touch = false, edits = null, source = PROGRAM, first = 'title' } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: width + 40, height: height + 40 }, colorScheme: 'dark', hasTouch: touch })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const calls = { timeline: [], puts: [], delay: 0 }
  // What each version has saved; the draft over the last one.
  const saved = { edits, versions: {} }
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    const live = path.match(/^\/api\/productions\/media\/(\d+)\/timeline$/)
    if (live) {
      const edits = request.postDataJSON().edits
      calls.timeline.push(edits)
      if (calls.delay) await new Promise(resolve => setTimeout(resolve, calls.delay))
      const timeline = await timelineFor(source, edits, saved.versions[live[1]]).catch(() => null)
      // The test is over, and its page with it.
      return timeline && !page.isClosed() ? route.fulfill({ json: { ok: true, timeline } }) : undefined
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
    if (/^\/api\/productions\/media\/\d+\/revision$/.test(path)) {
      // These tests save once, over the program.
      saved.versions[101] = request.postDataJSON().edits
      saved.edits = null
      return route.fulfill({ json: { asset_id: 1, revision_id: 2, media_id: 101, revision_number: 2 } })
    }
    if (/^\/api\/productions\/media\/\d+\/program$/.test(path)) return route.fulfill({ json: { filename: 'video.py', source } })
    if (/^\/api\/productions\/media\/\d+\/frames$/.test(path)) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' })
    if (path.endsWith('/markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await open(page, width, height, first)
  return { page, calls, saved, reopen: () => open(page, width, height, first) }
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
  await expect.poll(() => lastKeys(calls, 'blur')).toEqual([[2, 0, 'smooth', 'hand']])
  await expect(sheet.locator('[data-sheet-row="title:blur"]')).toBeVisible()
  // A double-click on a row adds one there, at the value it has there.
  const rot = await page.locator('[data-sheet-row="title:rotation"]').boundingBox()
  const r0 = await centerOf(page, KEY('rotation', 0))
  await page.mouse.dblclick(r0.x + pps * 0.75, rot.y + rot.height / 2)
  await expect.poll(() => lastKeys(calls, 'rotation')?.length).toBe(3)
  const added = lastKeys(calls, 'rotation')[1]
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
async function touch(page, selector, { dx = 0, dy = 0, holdMs = 0, up = true } = {}) {
  await page.evaluate(async ({ selector, dx, dy, holdMs, up }) => {
    const el = document.querySelector(selector)
    const b = el.getBoundingClientRect()
    const x = b.x + b.width / 2
    const y = b.y + b.height / 2
    const ev = (type, cx, cy = y) => el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, pointerId: 9, pointerType: 'touch', isPrimary: true, button: type === 'pointermove' ? -1 : 0, buttons: type === 'pointerup' ? 0 : 1, clientX: cx, clientY: cy }))
    ev('pointerdown', x)
    for (let i = 1; i <= (dx || dy ? 6 : 0); i++) ev('pointermove', x + (dx * i) / 6, y + (dy * i) / 6)
    if (holdMs) await new Promise(resolve => setTimeout(resolve, holdMs))
    if (up) ev('pointerup', x + dx, y + dy)
  }, { selector, dx, dy, holdMs, up })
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
  await expect.poll(() => JSON.stringify(lastKeys(calls, 'scale')?.[1])).toBe(JSON.stringify([1, 1, 'snappy', 'enter']))
  calls.delay = 0

  // A key taken out in the Motion panel moves the ones after it up its list; the picked key is still the one Delete takes.
  await page.locator(KEY('opacity', 2)).click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const motion = page.getByTestId('production-motion')
  await expect(motion.locator('[data-prop="opacity"]')).toHaveAttribute('aria-pressed', 'true')
  const [first, second] = lastKeys(calls, 'opacity')
  await motion.locator('[data-key="0"]').getByRole('button', { name: 'Take out this keyframe' }).click()
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(2)
  assert.ok(!lastKeys(calls, 'opacity').some(k => JSON.stringify(k) === JSON.stringify(first)))
  await expect(motion.locator('[data-key="1"]')).toHaveAttribute('data-picked', 'true')
  await page.mouse.move(10, 10)
  await sheet.hover()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')).toEqual([second])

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

/** A real finger (the browser's own scrolling and pointercancel included): down on a point, along `path`, held, up. */
async function finger(page, from, path, { holdMs = 0 } = {}) {
  const cdp = await page.context().newCDPSession(page)
  const send = (type, p) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: p ? [{ x: p.x, y: p.y }] : [] })
  await send('touchStart', from)
  let at = from
  for (const { dx = 0, dy = 0 } of path) {
    for (let i = 1; i <= 8; i++) { await send('touchMove', { x: at.x + (dx * i) / 8, y: at.y + (dy * i) / 8 }); await page.waitForTimeout(16) }
    at = { x: at.x + dx, y: at.y + dy }
  }
  if (holdMs) await page.waitForTimeout(holdMs)
  await send('touchEnd')
  await cdp.detach()
}
const hiddenIn = calls => Object.entries(calls.timeline.at(-1)?.overrides || {}).filter(([, o]) => o.hidden).map(([id]) => id)
const pickedNames = page => page.locator('[data-sheet-row*=":"] [data-key][aria-pressed="true"]').evaluateAll(els => els.map(e => e.dataset.key))
async function openSheet(page) {
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-keyframes').click()
  await settled(page, KEY('opacity', 1))
}

test('Delete is for keys only while the sheet is in view, and a held one stays with it', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { width: 400 })
  await openSheet(page)
  await page.locator(KEY('opacity', 3)).click()
  await page.keyboard.down('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(3)
  await page.locator(KEY('opacity', 1)).click()
  // Still held while the properties take the timeline's place: nothing more goes.
  await page.getByTestId('production-panel-open').click()
  await expect(page.getByTestId('production-dope-sheet')).toHaveCount(0)
  for (let i = 0; i < 3; i++) await page.keyboard.down('Delete')
  await page.waitForTimeout(300)
  assert.deepEqual(hiddenIn(calls), [])
  assert.equal(lastKeys(calls, 'opacity').length, 3)
  await page.keyboard.up('Delete')
  // Pressed anew with no sheet in view, it takes the item, not a key nobody sees.
  await page.keyboard.press('Delete')
  await expect.poll(() => hiddenIn(calls)).toEqual(['title'])
  assert.equal(lastKeys(calls, 'opacity').length, 3)
})

test('fingers on the sheet: swipes scroll, a sideways drag moves a key, taps step through keys past the end', { timeout: 120000 }, async t => {
  // Two turns after the title's end, as when it was made shorter.
  const edits = { overrides: { title: { motion: { keys: { rotation: [[0, -8, 'linear'], [5, 3, 'smooth'], [6, 0, 'smooth']] } } } }, takes: {}, params: {} }
  const { page, calls } = await boot(t, { width: 400, touch: true, edits })
  await openSheet(page)
  const menu = page.locator('[data-escape-layer]')
  // Up or down from a key and held there: no menu, nothing moved.
  const before = calls.timeline.length
  await finger(page, await centerOf(page, KEY('scale', 1)), [{ dy: -30 }], { holdMs: 800 })
  await touch(page, KEY('scale', 1), { dy: -20, holdMs: 700 })
  await expect(menu).toHaveCount(0)
  assert.equal(calls.timeline.length, before)
  // Held still, there is.
  await finger(page, await centerOf(page, KEY('scale', 1)), [], { holdMs: 800 })
  // It stays when the finger lifts, and nothing in it is chosen by that.
  await page.waitForTimeout(200)
  await expect(menu.getByText('Snappy', { exact: true })).toBeVisible()
  assert.equal(calls.timeline.length, before)
  await page.touchscreen.tap(...Object.values(await centerOf(page, '[data-escape-layer] >> text="Snappy"')))
  await expect.poll(() => lastKeys(calls, 'scale')?.[1][2]).toBe('snappy')
  await expect(menu).toHaveCount(0)
  // Sideways moves the key.
  await finger(page, await centerOf(page, KEY('scale', 1)), [{ dx: 40 }])
  await expect.poll(() => lastKeys(calls, 'scale')?.[1][0] > 0.6).toBe(true)

  // The two past the end sit in one place: each tap takes the next, and its name says where it really is.
  const end = await centerOf(page, KEY('rotation', 1))
  const other = await centerOf(page, KEY('rotation', 2))
  assert.ok(Math.abs(end.x - other.x) < 0.1)
  await page.touchscreen.tap(end.x, end.y)
  const first = await pickedNames(page)
  assert.equal(first.length, 1)
  await page.touchscreen.tap(end.x, end.y)
  const second = await pickedNames(page)
  assert.deepEqual([...first, ...second].sort(), ['title|rotation|1', 'title|rotation|2'])
  await page.touchscreen.tap(end.x, end.y)
  assert.deepEqual(await pickedNames(page), first)
  await expect(page.locator(KEY('rotation', 1))).toHaveAttribute('title', /0:05\.00.*after the end/)
  await expect(page.locator(KEY('rotation', 2))).toHaveAttribute('title', /0:06\.00.*after the end/)

  // Zoomed in, a sideways swipe over the rows moves along the video, as it does over the tracks.
  for (let i = 0; i < 3; i++) await page.getByRole('button', { name: 'Zoom in' }).click()
  const strip = page.getByTestId('production-strip')
  await strip.evaluate(el => { el.scrollLeft = 0 })
  const b = await strip.boundingBox()
  const row = await page.locator('[data-sheet-row="title:rotation"]').boundingBox()
  // (Away from the keys: the browser gives a touch to a button within a finger's width.)
  await finger(page, { x: b.x + 100, y: row.y + row.height / 2 }, [{ dx: -80 }])
  await expect.poll(() => strip.evaluate(el => el.scrollLeft)).toBeGreaterThan(40)
})

test('the panel follows each pick and builds on a drag that is not back yet', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { height: 520 })
  await openSheet(page)
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await settled(page, KEY('opacity', 1))
  const motion = page.getByTestId('production-motion')
  const on = prop => expect(motion.locator(`[data-prop="${prop}"]`)).toHaveAttribute('aria-pressed', 'true')
  await page.locator(KEY('opacity', 1)).click()
  await on('opacity')
  await motion.locator('[data-prop="rotation"]').click()
  await on('rotation')
  await page.locator(KEY('opacity', 2)).click()
  await on('opacity')

  // Another way in, and its length, chosen before the video is back from a drag: all three hold.
  await page.locator(KEY('rotation', 1)).click()
  calls.delay = 1500
  const from = lastKeys(calls, 'rotation')
  assert.equal(from, undefined)
  await drag(page, await centerOf(page, KEY('rotation', 1)), 60)
  await expect(motion.locator('[data-key="1"]')).not.toContainText('1.50 s')
  await motion.locator('[data-enter="fade"]').click()
  await motion.locator('[data-exit="none"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.motion?.exit, { timeout: 8000 }).toBe(null)
  const hand = calls.timeline.at(-1).overrides.title.motion
  assert.equal(hand.enter.kind, 'fade')
  assert.ok(hand.keys.rotation[1][0] > 1.55, JSON.stringify(hand))
  calls.delay = 0
  await page.waitForTimeout(1700)
})

test('a box takes only the rows in view', { timeout: 120000 }, async t => {
  const keys = Object.fromEntries([['x', 0.1], ['y', 0.1], ['blur', 0.2], ['tracking', 20]].map(([p, v]) => [p, [[0.5, 0, 'linear'], [1, v, 'smooth']]]))
  const { page, calls } = await boot(t, { height: 520, edits: { overrides: { title: { motion: { keys } } }, takes: {}, params: {} } })
  const sheet = page.getByTestId('production-dope-sheet')
  await openSheet(page)
  const room = await sheet.evaluate(el => { const r = el.getBoundingClientRect(); return { top: r.top, bottom: r.bottom } })
  const rows = await sheet.locator('[data-sheet-row*=":"]').evaluateAll((els, room) => els.map(e => { const r = e.getBoundingClientRect(); return { prop: e.dataset.sheetRow.split(':')[1], seen: (r.top + r.bottom) / 2 <= room.bottom } }), room)
  const unseen = rows.filter(r => !r.seen).map(r => r.prop)
  assert.ok(unseen.length > 0, JSON.stringify(rows))
  // From the first property's row, pulled far below the sheet.
  const op = await page.locator('[data-sheet-row="title:opacity"]').boundingBox()
  const strip = await page.getByTestId('production-strip').boundingBox()
  await page.mouse.move(strip.x + strip.width - 4, op.y + 3)
  await page.mouse.down()
  await page.mouse.move(strip.x + 40, room.bottom + 30, { steps: 4 })
  await page.mouse.move(strip.x - 20, room.bottom + 60, { steps: 4 })
  const drawn = await page.getByTestId('production-dope-box').boundingBox()
  assert.ok(drawn.y + drawn.height <= room.bottom + 1 && drawn.x >= strip.x - 1, JSON.stringify({ drawn, room, strip }))
  await page.mouse.up()
  const took = new Set((await pickedNames(page)).map(n => n.split('|')[1]))
  assert.deepEqual([...took].sort(), rows.filter(r => r.seen).map(r => r.prop).sort())
  await sheet.hover()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'opacity')).toEqual([])
  // The rest is as it was: two keys where they were set by hand, the program's own elsewhere.
  for (const p of unseen) assert.equal(lastKeys(calls, p)?.length, keys[p]?.length)
})

/** Keys without where they came from: what the program wrote is the copy's own in a copy. */
const bare = keys => Object.fromEntries(Object.entries(keys || {}).map(([p, l]) => [p, l.map(k => k.slice(0, 3))]))
const itemOf = (doc, id) => doc.tracks.flatMap(t => t.items).find(i => i.id === id)
/** What the program makes of the last draft the editor sent: how an item moves. */
const motionOf = async (calls, id, source = PROGRAM) => itemOf((await run(source, calls.timeline.at(-1))).timeline, id).motion
const HAND = (motion, id = 'title') => ({ overrides: { [id]: { motion } }, takes: {}, params: {} })
async function openMotion(page) {
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await settled(page, '[data-key^="title|"] >> nth=0')
  return page.getByTestId('production-motion')
}
/** Type a number into a value of the Motion panel. */
async function typeValue(page, row, label, text) {
  await row.getByTitle('Drag to adjust · click to edit').nth(label === 'When' ? 0 : 1).click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type(text)
  await page.keyboard.press('Enter')
}

test('a key changed in the panel changes only its item, and stays picked', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { source: MANY })
  await openSheet(page)
  const sheet = page.getByTestId('production-dope-sheet')
  await page.locator('[data-item="who"]').click({ modifiers: ['Control'] })
  const motion = await openMotion(page)
  await sheet.locator(KEY('opacity', 1, 'who')).click()
  const row = motion.locator('[data-picked="true"]')
  await typeValue(page, row, 'Value', '91')
  await expect.poll(() => lastKeys(calls, 'opacity', 'who')?.[1][1]).toBe(0.91)
  await expect(row).toHaveCount(1)
  await expect(sheet.locator(KEY('opacity', 1, 'who'))).toHaveAttribute('aria-pressed', 'true')
  // Its time and its ease, then a key more and one less: all the while the other item is as it was.
  await row.locator('select').selectOption('snappy')
  await expect.poll(() => lastKeys(calls, 'opacity', 'who')?.[1][2]).toBe('snappy')
  await expect(row).toHaveCount(1)
  await typeValue(page, row, 'When', '0.75')
  await expect.poll(() => lastKeys(calls, 'opacity', 'who')?.[1][0]).toBe(0.75)
  await expect(row).toHaveCount(1)
  await goToFrame(page, 48)
  await motion.getByTestId('production-add-key').click()
  await expect.poll(() => lastKeys(calls, 'opacity', 'who')?.length).toBe(3)
  await motion.locator('[data-key="2"]').getByRole('button', { name: 'Take out this keyframe' }).click()
  await expect.poll(() => lastKeys(calls, 'opacity', 'who')?.length).toBe(2)
  assert.equal(calls.timeline.at(-1).overrides.title, undefined)
  // A way in is for all that are selected.
  await motion.locator('[data-enter="blur"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.motion?.enter?.kind).toBe('blur')
  assert.equal(calls.timeline.at(-1).overrides.who.motion.enter.kind, 'blur')
})

test('of close keys the nearest is taken hold of, by a finger too', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { width: 400, touch: true, edits: HAND({ keys: { opacity: [[0, 0, 'linear'], [0.25, 1, 'out'], [0.5, 0.4, 'smooth']] } }) })
  await openSheet(page)
  const at = [await centerOf(page, KEY('opacity', 0)), await centerOf(page, KEY('opacity', 1)), await centerOf(page, KEY('opacity', 2))]
  t.diagnostic(`${(at[1].x - at[0].x).toFixed(1)} px apart`)
  assert.ok(at[1].x - at[0].x < 14)
  for (const i of [0, 1, 2, 1, 0]) {
    await page.touchscreen.tap(at[i].x, at[i].y)
    assert.deepEqual(await pickedNames(page), [`title|opacity|${i}`])
  }
  await finger(page, at[0], [{ dx: 40 }])
  // The starting draft already has three keys. Wait for the first to move past the other two.
  await expect.poll(() => lastKeys(calls, 'opacity')?.find(([, value]) => value === 0)?.[0]).toBeGreaterThan(0.5)
  const keys = lastKeys(calls, 'opacity')
  assert.equal(keys.length, 3)
  assert.deepEqual(keys.filter(([, value]) => value !== 0).map(k => k.slice(0, 3)), [[0.25, 1, 'out'], [0.5, 0.4, 'smooth']])
})

test('a finger held on a key opens its menu, and lifting it chooses nothing, on a phone and unfolded', { timeout: 120000 }, async t => {
  for (const size of [{ width: 400, height: 850 }, { width: 750, height: 750 }]) {
    const { page, calls } = await boot(t, { ...size, touch: true, source: MANY })
    await openSheet(page)
    if (SHOTS && size.width === 750) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-foldable.png') })
    for (const id of ['title', 'who']) {
      await page.locator(`[data-item="${id}"]`).click()
      const prop = id === 'who' ? 'x' : 'scale'
      await settled(page, KEY(prop, 1, id))
      const before = calls.timeline.length
      await finger(page, await centerOf(page, KEY(prop, 1, id)), [], { holdMs: 730 })
      await page.waitForTimeout(250)
      await expect(page.locator('[data-escape-layer]').getByText('Winds up', { exact: true })).toBeVisible()
      assert.equal(calls.timeline.length, before, `${size.width}: nothing was changed`)
      await page.keyboard.press('Escape')
    }
  }
})

test('keys past a trimmed end come back in as far apart as they were', { timeout: 120000 }, async t => {
  const keys = { opacity: [[0, 0, 'linear'], [1.5, 0.93, 'smooth'], [2, 0.87, 'smooth']] }
  const { page, calls } = await boot(t, { edits: { overrides: { title: { out_delta: -2.7917, motion: { exit: null, keys } } }, takes: {}, params: {} } })
  await openSheet(page)
  const sheet = page.getByTestId('production-dope-sheet')
  const pps = await page.evaluate(() => (document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect().x - document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect().x) / 0.5)
  const end = sheet.locator('[data-sheet-row="title"] [data-past]')
  await expect(end).toHaveCount(1)
  const b = await end.boundingBox()
  const at = { x: b.x + b.width / 2, y: b.y + b.height / 2 }
  // While dragged, the first is under the pointer; let go of, that is where it is.
  await page.mouse.move(at.x, at.y)
  await page.mouse.down()
  await page.mouse.move(at.x - pps * 0.2, at.y, { steps: 5 })
  await page.mouse.move(at.x - pps * 0.45, at.y, { steps: 5 })
  const shown = Number(await sheet.locator(KEY('opacity', 1)).getAttribute('data-at'))
  await page.mouse.up()
  await expect.poll(() => lastKeys(calls, 'opacity')?.[1][0] < 1).toBe(true)
  const [, one, two] = lastKeys(calls, 'opacity')
  assert.ok(Math.abs(one[0] - shown) < 1e-3, JSON.stringify({ one, shown }))
  assert.ok(Math.abs(two[0] - one[0] - 0.5) < 1e-3, JSON.stringify({ one, two }))
  assert.deepEqual([one[1], two[1]], [0.93, 0.87])
})

test('a duplicate moves the way the words it was made from do', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const pps = await page.evaluate(() => (document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect().x - document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect().x) / 0.5)
  await drag(page, await centerOf(page, KEY('scale', 1)), pps * 0.5)
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await expect.poll(() => Object.keys(calls.timeline.at(-1)?.added || {}).length).toBe(1)
  const id = Object.keys(calls.timeline.at(-1).added)[0]
  const [mine, copy] = [await motionOf(calls, 'title'), await motionOf(calls, id)]
  assert.equal(mine.keys.scale[1][0], 1)
  assert.deepEqual(bare(copy.keys), bare(mine.keys))
  assert.deepEqual([copy.enter, copy.exit], [mine.enter, mine.exit])
  // It is a copy: what is changed on it is changed on it alone.
  await expect(page.locator(`[data-key^="${id}|scale|"]`)).toHaveCount(2)
  await page.locator(KEY('scale', 0, id)).click()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'scale', id)?.length).toBe(1)
  assert.equal(lastKeys(calls, 'scale').length, 2)
})

test('one key at one time: at the very end, and added where there is one', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  // The first key dropped on the way out's last, 0.0001 s before the end: it takes its place.
  const [from, to] = [await centerOf(page, KEY('opacity', 0)), await centerOf(page, KEY('opacity', 3))]
  await drag(page, from, to.x - from.x + 30)
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(3)
  assert.equal(lastKeys(calls, 'opacity').filter(k => k[0] < -0.4 ? false : k[0] < 0 || k[0] > 3.7).length, 1, JSON.stringify(lastKeys(calls, 'opacity')))
  await page.keyboard.press('Control+z')
  // Added in the panel where there is a key: that one is picked.
  await page.locator(KEY('scale', 1)).click()
  await motion.locator('[data-prop="scale"]').click()
  await page.locator('[data-sheet-row="title:rotation"]').click({ position: { x: 300, y: 4 } })
  await goToFrame(page, 12)
  assert.deepEqual(await pickedNames(page), [])
  const before = calls.timeline.length
  await motion.getByTestId('production-add-key').click()
  await expect.poll(() => pickedNames(page)).toEqual(['title|scale|1'])
  await page.waitForTimeout(200)
  assert.equal(calls.timeline.length, before)
  await expect(motion.locator('[data-key]')).toHaveCount(2)
})

test('Escape stops a drag and puts the keys back', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const before = calls.timeline.length
  const key = page.locator(KEY('scale', 1))
  const at = await key.getAttribute('data-at')
  const from = await centerOf(page, KEY('scale', 1))
  await page.mouse.move(from.x, from.y)
  await page.mouse.down()
  await page.mouse.move(from.x + 90, from.y, { steps: 6 })
  assert.notEqual(await key.getAttribute('data-at'), at)
  await page.keyboard.press('Escape')
  await expect(key).toHaveAttribute('data-at', at)
  await page.mouse.move(from.x + 140, from.y, { steps: 3 })
  await page.mouse.up()
  await page.waitForTimeout(300)
  await expect(key).toHaveAttribute('data-at', at)
  assert.equal(calls.timeline.length, before)
  // The key is still picked; Escape with nothing under way lets go of it.
  assert.deepEqual(await pickedNames(page), ['title|scale|1'])
  await page.keyboard.press('Escape')
  assert.deepEqual(await pickedNames(page), [])
})

test('a way in or out chosen after a key was moved is what is seen', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  const pps = await page.evaluate(() => (document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect().x - document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect().x) / 0.5)
  await drag(page, await centerOf(page, KEY('scale', 1)), pps * 0.5)
  await expect.poll(() => lastKeys(calls, 'scale')?.[1][0]).toBe(1)
  // A key of the person's own, in the middle.
  await goToFrame(page, 48)
  await page.locator('[data-add-key="title:scale"]').click()
  await expect.poll(() => lastKeys(calls, 'scale')?.length).toBe(3)
  await typeValue(page, (motion.locator('[data-picked="true"]')), 'Value', '130')
  await expect.poll(() => lastKeys(calls, 'scale')?.[2][1]).toBe(1.3)
  // None: nothing grows in, and the person's key stays.
  await motion.locator('[data-enter="none"]').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).enter ?? null).toBe(null)
  assert.deepEqual((await motionOf(calls, 'title')).keys.scale, [[2, 1.3, 'smooth', 'hand']])
  // One step back brings the way in and its moved key again.
  await page.getByTestId('production-undo').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).enter?.kind).toBe('pop')
  assert.equal((await motionOf(calls, 'title')).keys.scale[1][0], 1)
  // The way out, moved and then None: at its last frame the title is all there.
  await drag(page, await centerOf(page, KEY('opacity', 2)), -pps * 0.4)
  await expect.poll(() => lastKeys(calls, 'opacity')?.[2][0] < -0.8).toBe(true)
  await motion.locator('[data-exit="none"]').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).exit ?? null).toBe(null)
  const last = (await motionOf(calls, 'title')).keys.opacity
  assert.deepEqual(last, [[0, 0, 'linear', 'enter'], [0.5, 1, 'out', 'enter']])
  // Another way out writes its own keys there.
  await motion.locator('[data-exit="pop"]').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).keys.opacity.length).toBe(4)
})

test('every selected part is on the sheet, by its words where it has any', { timeout: 120000 }, async t => {
  const { page } = await boot(t, { source: MANY, height: 900 })
  await openSheet(page)
  const all = ['title', 'who', 'star', 'arrow', 'square']
  for (const id of all.slice(1)) await page.locator(`[data-item="${id}"]`).click({ modifiers: ['Control'] })
  const names = page.getByTestId('production-dope-labels')
  await expect(page.locator('[data-sheet-row]:not([data-sheet-row*=":"])')).toHaveCount(5)
  await expect(names.locator('[data-sheet-label="who"]')).toContainText('Maya Okafor')
  const last = page.locator('[data-sheet-row="square:opacity"]')
  await last.scrollIntoViewIfNeeded()
  await expect(last).toBeVisible()
  if (SHOTS) {
    await page.getByTestId('production-dope-sheet').evaluate(el => { el.scrollTop = 0 })
    await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-many.png') })
  }
  // A template's parts are all called the same: their words tell them apart.
  await page.locator('[data-item="t-title"]').click()
  await expect(names.locator('[data-sheet-label="t-title"]')).toContainText('Fresh every night')
  await page.locator('[data-item="t-subtitle"]').click()
  await expect(names.locator('[data-sheet-label="t-subtitle"]')).toContainText('Main Street')
})

// One of everything that can be copied, some of it changed by hand, and captions, which cannot.
const LOGO = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" rx="2" fill="#22AAFF"/></svg>'
const KINDS = `@production(width=640, height=360, fps=24, background="#101014")
def build(p):
    a = p.card("one", dur=2, color="#1B1430")
    p.shape("shape", "star", box=(0.1, 0.1, 0.2, 0.3), sides=7, fill={"gradient": "ocean"}, stroke={"width": 0.01}, over=a, enter="pop", fade=0.3)
    p.arrow("arrow", (0.2, 0.8), (0.5, 0.5), bend=0.4, color="#FF4D2E", over=a)
    p.arrow("still", (0.6, 0.8), (0.8, 0.5), over=a, motion={"rotation": [(0, 0), (1, 20)]})
    p.callout("ring", "circle", box=(0.5, 0.4, 0.2, 0.3), over=a)
    p.icon("icon", "heart", box=(0.8, 0.1, 0.1, 0.18), color="#7CE0C3", over=a, enter="draw")
    p.icon("logo", svg=${JSON.stringify(LOGO)}, box=(0.02, 0.02, 0.1, 0.18), over=a)
    p.counter("count", 0, 900, prefix="$", place=(0.5, 0.3), look="bold_condensed", over=a)
    p.progress_bar("bar", box=(0.2, 0.9, 0.6, 0.02), over=a, motion={"progress": [(0, 0), (1.5, 1, "linear")]})
    p.lower_third("who", "Maya Okafor", "Head of Design", over=a, enter={"kind": "slide", "from": "left"})
    p.drawing("draw", """import doodla as dd
@dd.program(size=(200, 50))
def bar(p, t: float = 0.0, tint: str = "#FCA522"):
    p.no_stroke()
    p.fill(tint)
    p.rect(0, 0, 200 * min(1.0, 0.1 + t), 50)
""", box=(0.6, 0.02, 0.3, 0.1), moving=True, rate=12, over=a)
    p.template("q", "quote", over=a, quote="Cooked where people watch", by="Ana")
    p.text("words", "Look here", over=a, style="label", look="pill", align="left", position=(0.3, 0.6), fade=0.25, motion={"y": [(0, 0.1), (0.6, 0)]})
    b = p.card("two", dur=3, color="#2E4A3A", transition=("dissolve", 0.5))
    c = p.card("three", dur=3, color="#3A2A40")
    line = p.audio("vo", "line", at=0)
    p.captions("caps", line)
    p.text("said", "Look here now", over=a, position=(0.5, 0.2), enter={"kind": "words", "follow": line})
`

const elementOf = it => it.element ?? { text: it.text, style: it.style, align: it.align, position: it.placed, font_size: it.font_size }

test('everything Duplicate is offered for is copied whole', { timeout: 180000 }, async t => {
  const edits = { overrides: { arrow: { size: 1.5, position: [0.4, 0.4] }, who: { size: 0.8, position: [0.6, 0.5], element: { role: 'Chef' } }, 'q-marks': { size: 0.9 }, ring: { size: 1.4 }, shape: { element: { sides: 5 } } }, takes: {}, params: {} }
  const { page, calls } = await boot(t, { source: KINDS, edits, height: 900, first: 'shape' })
  const doc = async () => (await run(KINDS, calls.timeline.at(-1))).timeline
  const items = (await doc()).tracks.find(tr => tr.id === 'text').items.filter(i => i.id !== 'caps')
  assert.equal(items.length, 15)
  for (const { id } of items) {
    await page.locator(`[data-item="${id}"]`).evaluate(el => el.click())
    await expect(page.locator(`[data-item="${id}"]`)).toHaveAttribute('aria-pressed', 'true')
    const before = Object.keys(calls.timeline.at(-1)?.added || {})
    await page.getByRole('button', { name: 'Duplicate' }).click()
    await expect.poll(() => Object.keys(calls.timeline.at(-1)?.added || {}).length, { message: id }).toBe(before.length + 1)
    const copyId = Object.keys(calls.timeline.at(-1).added).find(i => !before.includes(i))
    // Selected, and the only one.
    await expect(page.locator(`[data-item="${copyId}"]`)).toHaveAttribute('aria-pressed', 'true')
    const now = await doc()
    const [was, copy] = [itemOf(now, id), itemOf(now, copyId)]
    assert.ok(copy, `${id}: ${now.warnings.join()}`)
    assert.deepEqual(elementOf(copy), elementOf(was), id)
    assert.deepEqual([copy.look, copy.look_style, copy.size, copy.placed], [was.look, was.look_style, was.size, was.placed], id)
    assert.deepEqual(bare(copy.motion?.keys), bare(was.motion?.keys), id)
    assert.deepEqual([copy.motion?.enter ?? null, copy.motion?.exit ?? null], [was.motion?.enter ?? null, was.motion?.exit ?? null], id)
    // Words that came in as they were said come in at the same moments.
    assert.deepEqual(copy.motion?.times, was.motion?.times, id)
    if (id === 'said') assert.equal(was.motion.times.length, 3)
    assert.ok(Math.abs(copy.duration - was.duration) < 1e-4, `${id}: ${copy.duration} for ${was.duration}`)
    if (['shape', 'words'].includes(id)) assert.deepEqual([copy.fade_in, copy.fade_out], [was.fade_in, was.fade_out], id)
    // One step.
    await page.getByTestId('production-undo').click()
    await expect.poll(() => Object.keys(calls.timeline.at(-1)?.added || {}).length, { message: id }).toBe(before.length)
  }
  // Captions belong to the voice they follow.
  await page.locator('[data-item="caps"]').evaluate(el => el.click())
  await expect(page.locator('[data-item="caps"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByRole('button', { name: 'Duplicate' })).toHaveCount(0)
})

test('a graphic and trimmed words with motion are duplicated, saved and there again, each on its own', { timeout: 120000 }, async t => {
  const { page, calls, saved, reopen } = await boot(t, { source: MANY })
  const pps = await page.evaluate(() => { const b = id => document.querySelector(`[data-item="${id}"]`).getBoundingClientRect(); return (b('open').x - b('night').x) / 4 })
  const select = async id => { await page.locator(`[data-item="${id}"]`).evaluate(el => el.click()); await expect(page.locator(`[data-item="${id}"]`)).toHaveAttribute('aria-pressed', 'true') }
  const added = () => Object.keys(calls.timeline.at(-1)?.added || {})
  // The words cut to 2 s, a key of theirs moved, then copied with the keys.
  await select('title')
  const end = await page.locator('[data-edge="end"][data-edge-of="title"]').boundingBox()
  await drag(page, { x: end.x + end.width / 2, y: end.y + end.height / 2 }, -2 * pps)
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.out_delta).toBeLessThan(-1.5)
  await page.getByTestId('production-keyframes').click()
  await settled(page, KEY('scale', 1))
  const step = await page.evaluate(() => (document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect().x - document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect().x) / 0.5)
  await drag(page, await centerOf(page, KEY('scale', 1)), step * 0.5)
  await expect.poll(() => lastKeys(calls, 'scale')?.[1][0]).toBe(1)
  await page.getByTestId('production-dope-sheet').hover()
  await page.keyboard.press('Control+d')
  await expect.poll(() => added().length).toBe(1)
  const words = added()[0]
  await expect(page.locator(`[data-item="${words}"]`)).toHaveAttribute('aria-pressed', 'true')
  // The arrow, 4 s long, does not fit over the next shot, of 3 s: its copy is where it is, a little beside it.
  await select('arrow')
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await expect.poll(() => added().length).toBe(2)
  const arrow = added().find(i => i !== words)
  await expect(page.locator(`[data-item="${arrow}"]`)).toHaveAttribute('aria-pressed', 'true')
  // The copy pointed the other way: the original points where it did.
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await page.getByRole('button', { name: 'Point the other way' }).click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.[arrow]?.element?.start).toEqual([0.63, 0.32])
  const draft = calls.timeline.at(-1)
  const { timeline: before } = await run(MANY, draft)
  await page.getByTestId('production-save').click()
  await expect.poll(() => page.evaluate(() => window.stage.shown())).toBe(101)
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  // Opened again: the saved version, with nothing in the draft.
  saved.versions[100] = saved.versions[101]
  assert.equal(saved.edits, null)
  await reopen()
  await expect(page.locator(`[data-item="${words}"]`)).toBeVisible()
  const { timeline: after } = await run(MANY, null, saved.versions[101])
  for (const id of ['title', 'arrow', words, arrow]) assert.deepEqual(itemOf(after, id), itemOf(before, id), id)
  const [title, copy, first, second] = ['title', words, 'arrow', arrow].map(id => itemOf(after, id))
  assert.deepEqual(bare(copy.motion.keys), bare(title.motion.keys))
  assert.equal(copy.motion.keys.scale[1][0], 1)
  assert.deepEqual([copy.text, copy.font_size, copy.look_style], [title.text, title.font_size, title.look_style])
  assert.ok(Math.abs(copy.duration - title.duration) < 1e-4 && title.duration < 2.5 && copy.start === 4, JSON.stringify([title.duration, copy.start, copy.duration]))
  assert.deepEqual(first.element.start, [0.32, 0.5])
  assert.deepEqual(second.element.start.map(v => Math.round(v * 1e4) / 1e4), [0.6581, 0.37])
  assert.deepEqual([first.start, first.duration, second.start, second.duration], [0, 4, 0, 4])
  assert.deepEqual(bare(second.motion.keys), bare(first.motion.keys))
  // On the sheet, and still each its own.
  await select(words)
  if (!(await page.getByTestId('production-dope-sheet').isVisible())) await page.getByTestId('production-keyframes').click()
  await expect(page.locator(`[data-key^="${words}|scale|"]`)).toHaveCount(2)
  await page.locator(KEY('scale', 0, words)).click()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastKeys(calls, 'scale', words)?.length).toBe(1)
  assert.equal(calls.timeline.at(-1).overrides.title, undefined)
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'dope-sheet-duplicate.png') })
})

test('what was just typed is what is copied', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { source: KINDS, height: 900, first: 'shape' })
  calls.delay = 400
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const select = id => page.locator(`[data-item="${id}"]`).evaluate(el => el.click())
  const added = () => calls.timeline.at(-1)?.added || {}
  for (const [id, field, typed, read] of [
    ['who', 'Name', 'Moonrise', it => it.element.name], ['count', 'Before the number', 'SEA ', it => it.element.prefix], ['words', 'Words', 'Over there', it => it.text],
  ]) {
    await select(id)
    const box = page.getByRole('textbox', { name: field, exact: true })
    await box.click()
    await page.keyboard.press('Control+a')
    await page.keyboard.type(typed)
    // At once, by the keys: off the field, and copied.
    const took = await page.evaluate(() => { const t = performance.now(); document.activeElement.blur(); return t })
    await page.locator(`[data-item="${id}"]`).evaluate(el => el.click())
    await page.keyboard.press('Control+c')
    assert.ok(await page.evaluate(t => performance.now() - t, took) < 100)
    await expect.poll(() => JSON.stringify(calls.timeline.at(-1)?.overrides?.[id] || {})).toContain(typed)
    const before = Object.keys(added())
    await select('three')
    await page.getByTestId('production-stage').hover()
    await page.keyboard.press('Control+v')
    await expect.poll(() => Object.keys(added()).length).toBe(before.length + 1)
    const copy = Object.keys(added()).find(i => !before.includes(i))
    const now = (await run(KINDS, calls.timeline.at(-1))).timeline
    assert.deepEqual([read(itemOf(now, copy)), read(itemOf(now, id))], [typed, typed], id)
  }
})

test('None takes out exactly the way in, moved and eased anew as it was, and nothing of the person\'s', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  const pps = await page.evaluate(() => (document.querySelector('[data-key="title|scale|1"]').getBoundingClientRect().x - document.querySelector('[data-key="title|scale|0"]').getBoundingClientRect().x) / 0.5)
  await drag(page, await centerOf(page, KEY('scale', 1)), pps * 0.7)
  await drag(page, await centerOf(page, KEY('scale', 0)), pps * 0.3)
  for (const i of [0, 1]) {
    await page.locator(KEY('scale', i)).click()
    await motion.locator('[data-picked="true"] select').selectOption('smooth')
    await typeValue(page, motion.locator('[data-picked="true"]'), 'Value', i ? '140' : '20')
  }
  await expect.poll(() => lastKeys(calls, 'scale')?.map(k => k[1])).toEqual([0.2, 1.4])
  // One of the person's own, inside the ramp.
  await goToFrame(page, 18)
  await page.locator('[data-add-key="title:scale"]').click()
  await expect.poll(() => lastKeys(calls, 'scale')?.length).toBe(3)
  const mine = lastKeys(calls, 'scale').find(k => k[3] === 'hand')
  await motion.locator('[data-enter="none"]').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).enter ?? null).toBe(null)
  assert.deepEqual((await motionOf(calls, 'title')).keys.scale, [mine])
})

test('each change of a key is a step of its own, and a key pressed alone is what the panel shows', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  await page.locator(KEY('scale', 1)).click()
  const row = motion.locator('[data-picked="true"]')
  // Quick, one after the other: a value, another, an ease, a time.
  await typeValue(page, row, 'Value', '120')
  await typeValue(page, row, 'Value', '150')
  await row.locator('select').selectOption('linear')
  await typeValue(page, row, 'When', '0.8')
  const now = () => lastKeys(calls, 'scale')?.[1].slice(0, 3)
  await expect.poll(now).toEqual([0.7917, 1.5, 'linear'])
  for (const want of [[0.5, 1.5, 'linear'], [0.5, 1.5, 'overshoot'], [0.5, 1.2, 'overshoot'], undefined]) {
    await page.getByTestId('production-undo').click()
    await expect.poll(now).toEqual(want)
  }
  // The keys as they were are on their way back: until then they are not to be taken hold of.
  await expect(page.locator('[data-sheet-row][aria-busy="true"]')).toHaveCount(0)
  // A box over two properties, then one of its keys: the panel goes to that key's.
  const [a, b] = [await centerOf(page, KEY('opacity', 1)), await centerOf(page, KEY('scale', 1))]
  await drag(page, { x: a.x + 24, y: a.y - 6 }, -46, { dy: b.y - a.y + 12 })
  assert.deepEqual((await pickedNames(page)).sort(), ['title|opacity|1', 'title|scale|1'])
  for (const prop of ['scale', 'opacity', 'scale']) {
    await page.locator(KEY(prop, 1)).click()
    await expect(motion.locator(`[data-prop="${prop}"]`)).toHaveAttribute('aria-pressed', 'true')
  }
})

test('keys of a way in just replaced are not to be had while the new ones are on their way', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  calls.delay = 1200
  await motion.locator('[data-enter="fade"]').click()
  const n = calls.timeline.length
  await drag(page, await centerOf(page, KEY('scale', 1)), 60)
  // Those of a list it has nothing to do with are.
  await drag(page, await centerOf(page, KEY('rotation', 1)), 60)
  await expect.poll(() => calls.timeline.length, { timeout: 6000 }).toBeGreaterThan(n)
  await expect.poll(() => lastKeys(calls, 'rotation')?.length).toBe(2)
  assert.equal(lastKeys(calls, 'scale'), undefined)
  await expect(page.locator(KEY('scale', 1))).toHaveCount(0, { timeout: 6000 })
  const now = await motionOf(calls, 'title')
  assert.deepEqual([now.enter.kind, now.keys.scale], ['fade', undefined])
})

test('a copy made before the video is back from a change is of what was changed', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { source: KINDS, height: 900, first: 'shape' })
  const select = async id => { await page.locator(`[data-item="${id}"]`).evaluate(el => el.click()); await expect(page.locator(`[data-item="${id}"]`)).toHaveAttribute('aria-pressed', 'true') }
  const added = () => calls.timeline.at(-1)?.added || {}
  // A voice line cut by a second at its end, and copied before the answer.
  await select('vo')
  const end = await page.locator('[data-edge="end"][data-edge-of="vo"]').boundingBox()
  const long = (await page.locator('[data-item="vo"]').boundingBox()).width
  calls.delay = 700
  await drag(page, { x: end.x + end.width / 2, y: end.y + end.height / 2 }, -long / 2)
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+d')
  await expect.poll(() => Object.keys(added()).length, { timeout: 8000 }).toBe(1)
  let now = (await run(KINDS, calls.timeline.at(-1))).timeline
  const [was, copy] = [itemOf(now, 'vo'), itemOf(now, Object.keys(added())[0])]
  assert.ok(was.src_out < 1.2, `cut at ${was.src_out}`)
  assert.deepEqual([copy.src_in, copy.src_out], [was.src_in, was.src_out])
  await expect(page.locator(`[data-item="${copy.id}"]`)).toHaveAttribute('aria-pressed', 'true')
  // A way in picked, taken back, and at once a copy, by the keys and by copy and paste: with the way in there was.
  calls.delay = 0
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await select('who')
  await page.getByTestId('production-motion').locator('[data-enter="pop"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.who?.motion?.enter?.kind).toBe('pop')
  await expect(page.getByTestId('production-motion').locator('[data-enter="pop"]')).toHaveAttribute('aria-pressed', 'true')
  await page.waitForTimeout(400)
  calls.delay = 700
  const before = Object.keys(added())
  await page.getByTestId('production-undo').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+c')
  await page.keyboard.press('Control+d')
  await expect.poll(() => Object.keys(added()).length, { timeout: 8000 }).toBe(before.length + 1)
  await page.keyboard.press('Control+v')
  await expect.poll(() => Object.keys(added()).length, { timeout: 8000 }).toBe(before.length + 2)
  now = (await run(KINDS, calls.timeline.at(-1))).timeline
  assert.equal(itemOf(now, 'who').motion.enter.kind, 'slide')
  for (const id of Object.keys(added()).filter(i => !before.includes(i))) assert.deepEqual([itemOf(now, id).motion.enter.kind, bare(itemOf(now, id).motion.keys)], ['slide', bare(itemOf(now, 'who').motion.keys)], id)
})

test('the length of a way in dragged past a key of the person\'s and back leaves it, each drag one step', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await openSheet(page)
  const motion = await openMotion(page)
  await goToFrame(page, 24)
  await page.locator('[data-add-key="title:opacity"]').click()
  await expect.poll(() => lastKeys(calls, 'opacity')?.length).toBe(5)
  const began = lastKeys(calls, 'opacity')
  const takes = motion.getByRole('slider', { name: 'Takes' }).first()
  await takes.scrollIntoViewIfNeeded()
  const b = await takes.boundingBox()
  const x = dur => b.x + 7 + (b.width - 14) * ((dur - 0.1) / 2.9)
  const y = b.y + b.height / 2
  const slide = async (...to) => { for (const dur of to) await page.mouse.move(x(dur), y, { steps: 12 }) }
  await page.mouse.move(x(0.5), y)
  await page.mouse.down()
  await slide(1.5)
  await expect.poll(() => lastKeys(calls, 'opacity')?.find(k => k[3] === 'enter' && k[0] > 0)?.[0]).toBe(1.5)
  assert.ok(lastKeys(calls, 'opacity').some(k => k[0] === 1 && k[3] === 'hand'))
  await slide(0.5)
  await page.mouse.up()
  await expect.poll(() => lastKeys(calls, 'opacity')).toEqual(began)
  // Two drags, one right after the other: two steps.
  const length = () => calls.timeline.at(-1)?.overrides?.title?.motion?.enter?.dur
  for (const [from, to] of [[0.5, 1], [1, 2]]) { await page.mouse.move(x(from), y); await page.mouse.down(); await slide(to); await page.mouse.up() }
  await expect.poll(length).toBe(2)
  await page.getByTestId('production-undo').click()
  await expect.poll(length).toBe(1)
  await page.getByTestId('production-undo').click()
  await expect.poll(async () => (await motionOf(calls, 'title')).enter.dur).toBe(0.5)
  // How words come out, chosen twice in a hurry: two steps.
  await motion.locator('[data-enter="words"]').click()
  await motion.locator('[data-prop="reveal"]').click()
  const by = () => calls.timeline.at(-1)?.overrides?.title?.motion?.by
  await expect.poll(by).toBe('words')
  await motion.getByRole('radio', { name: 'Letters' }).click()
  await motion.getByRole('radio', { name: 'Typing' }).click()
  await expect.poll(by).toBe('typewriter')
  await page.getByTestId('production-undo').click()
  await expect.poll(by).toBe('letters')
  await page.getByTestId('production-undo').click()
  await expect.poll(by).toBe('words')
})

test('until a copy is there nothing meant for it goes into the original, and picking something else is picking that', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { source: MANY })
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await page.locator('[data-item="title"]').click()
  await page.waitForTimeout(400)
  calls.delay = 490
  const added = () => Object.keys(calls.timeline.at(-1)?.added || {})
  const at = await page.getByTestId('production-words').first().boundingBox()
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.waitForTimeout(200)
  // A press where the words are, and letters: at the original nothing happens, and none of them is a shortcut.
  await page.mouse.click(at.x + 20, at.y + 15)
  await page.keyboard.type('swq', { delay: 20 })
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'duplicate-waiting.png') })
  await expect.poll(() => added().length).toBe(1)
  const copy = added()[0]
  await expect(page.locator(`[data-item="${copy}"]`)).toHaveAttribute('aria-pressed', 'true')
  assert.equal(calls.timeline.at(-1).overrides.title, undefined)
  // Now it is the copy's.
  await page.getByTestId('production-words').first().click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type('Sunset')
  await expect.poll(() => calls.timeline.at(-1).overrides[copy]?.text, { timeout: 8000 }).toBe('Sunset')
  assert.equal(calls.timeline.at(-1).overrides.title, undefined)
  // Something else picked while another one is made: it stays picked, and the playhead where it is.
  await page.locator('[data-item="arrow"]').click()
  await page.waitForTimeout(1200)
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.waitForTimeout(150)
  await page.locator('[data-item="star"]').click()
  const time = await page.getByTestId('production-time').innerText()
  await expect.poll(() => added().length).toBe(2)
  const other = added().find(i => i !== copy)
  await expect(page.locator(`[data-item="${other}"]`)).toBeVisible()
  await page.waitForTimeout(300)
  await expect(page.locator('[data-item="star"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator(`[data-item="${other}"]`)).toHaveAttribute('aria-pressed', 'false')
  assert.equal(await page.getByTestId('production-time').innerText(), time)
  // All of them picked meanwhile stay picked too.
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.waitForTimeout(100)
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+a')
  const picked = () => page.locator('[data-item][aria-pressed="true"]').count()
  assert.ok(await picked() > 4)
  await expect.poll(() => added().length).toBe(3)
  await page.waitForTimeout(900)
  assert.ok(await picked() > 4)
  await page.locator('[data-item="star"]').click()
  // And what is picked can be changed at once.
  await expect(page.getByTestId('production-element')).toBeVisible()
  assert.equal(await page.locator('[data-testid="production-panel"] [inert]').count(), 0)
})
