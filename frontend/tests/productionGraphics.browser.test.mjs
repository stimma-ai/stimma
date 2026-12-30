// Words drawn by the server, frame by frame, in the video editor. The real
// backend lays out and draws a video's titles (its program, its looks and its
// frame cache); a fake server hands those frames to the real editor, at first
// with none ready, so the test sees the editor wait without stalling and then
// show the very pixels the export uses. With PRODUCTION_SHOTS_DIR set it keeps
// screenshots of each title in the editor.
import assert from 'node:assert/strict'
import test from 'node:test'
import { execFile, execFileSync } from 'node:child_process'
import { promisify } from 'node:util'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const backend = fileURLToPath(new URL('../../backend', import.meta.url))
const scratch = mkdtempSync(join(tmpdir(), 'production-graphics-'))

// ---- the real backend draws the titles ----------------------------------------------

const PROGRAM = `@production(width=1280, height=720, fps=24, background="#101014")
def build(p):
    a = p.card("night", dur=2.5, color="#1B1430")
    p.text("title", "Night market", over=a, style="title", look="neon", size=110, enter="pop",
           exit={"kind": "slide", "from": "right"}, motion={"rotation": [(0, -8), (0.8, 0)]})
    b = p.card("maya", dur=2.5, color="#2E4A3A", transition=("dissolve", 0.4))
    p.text("name", "Maya Okafor · Head of Design", over=b, look="lower_third")
    c = p.card("quiet", dur=2.5, color="#EFE7DA", transition=("dissolve", 0.4))
    p.text("quote", "The quiet part, said out loud", over=c, style="title", look="editorial", color="#2B2118", size=84,
           emphasis=[{"words": "quiet part", "fill": "#B5401F", "italic": False, "weight": 700}])
    d = p.card("move", dur=2.5, color="#141414", transition=("dissolve", 0.4))
    p.text("kinetic", "Make it move", over=d, style="title", look="bold_condensed", size=150,
           emphasis=[{"words": "move", "highlight": "#FF4D2E"}], enter="words")
    e = p.card("sale", dur=2.5, color="#1F3B73", transition=("dissolve", 0.4))
    p.text("poster", "Fresh every night", over=e, style="title", look="poster", fill={"gradient": "sunset"}, size=120)
    f = p.card("cap", dur=2.5, color="#3A3F47", transition=("dissolve", 0.4))
    p.text("caption", "Every stall has a story", over=f, look="pill")
`
// Graphics of every kind, over pictures, for the elements' test and screenshots.
const ELEMENTS = `@production(width=960, height=540, fps=24, background="#101014")
def build(p):
    a = p.card("explain", dur=3, color="#2B3A4A")
    p.shape("panel", "rounded", box=(0.08, 0.12, 0.36, 0.3), fill={"gradient": "ocean"}, over=a, enter="pop")
    p.arrow("point", (0.18, 0.82), (0.52, 0.52), bend=0.4, color="#FFFFFF", over=a)
    p.callout("ring", "circle", box=(0.56, 0.42, 0.16, 0.24), over=a)
    p.icon("ok", "check", box=(0.8, 0.14, 0.1, 0.18), color="#7CE0C3", over=a, enter="draw")
    b = p.card("promo", dur=3, color="#1B1B22", transition=("dissolve", 0.4))
    p.lower_third("who", "Maya Okafor", "Head of Design", over=b, enter={"kind": "wipe", "dur": 0.6})
    p.counter("count", 0, 12500, prefix="$", place=(0.5, 0.38), over=b, look="bold_condensed")
    p.progress_bar("bar", box=(0.2, 0.62, 0.6, 0.016), over=b, motion={"progress": [(0, 0), (2.5, 1, "linear")]})
    c = p.card("words", dur=4, color="#3A2A40", transition=("dissolve", 0.4))
    p.callout("spot", "spotlight", box=(0.3, 0.12, 0.4, 0.5), over=c)
    line = p.audio("vo", "line", at=6)
    p.captions("caps", line, mode="highlight")
    p.text("tilt", "Turned as it moves", over=c, position=(0.3, 0.8), motion={"rotation": [(0, -14)], "x": [(0, 0), (4, 0.2, "linear")], "scale": [(0, 0.8)]})
    d = p.card("open", dur=3, color="#1B1430", transition=("dissolve", 0.4))
    p.template("t", "title", over=d, title="Night market", subtitle="Every Friday on Main Street")
    e = p.card("quote", dur=3, color="#EFE7DA", transition=("dissolve", 0.4))
    p.template("q", "quote", over=e, quote="The best food is cooked where people can watch.", by="Ana, stall 12", color="#2B2118")
    f = p.card("chapter", dur=3, color="#141414", transition=("dissolve", 0.4))
    p.template("ch", "chapter", over=f, number=2, title="The kitchens")
    g = p.card("end", dur=3, color="#1F3B73", transition=("dissolve", 0.4))
    p.template("bye", "end", over=g, title="See you there", action="Plan your visit", link="nightmarket.example", icon="pin")
`
// Things picked together: a title over a backdrop, words with an arrow and a picture on top, and words that move.
const GROUP = `@production(width=960, height=540, fps=24, background="#101014")
def build(p):
    a = p.card("open", dur=3, color="#1B1430")
    p.template("t", "title", over=a, title="Night market", subtitle="Every Friday on Main Street", background="#2B1B4A")
    p.text("cap1", "Doors open at six", over=a)
    b = p.card("mix", dur=3, color="#2B3A4A")
    p.layer("pip", "pic", over=b, box={"x": 560, "y": 70, "w": 240, "h": 135})
    p.arrow("point", (0.24, 0.72), (0.54, 0.36), bend=0.4, width=0.014, color="#FFFFFF", over=b)
    p.text("note", "Look over here at this", over=b, position=(0.24, 0.3), size=40, wrap=0.24)
    p.text("cap2", "Every stall has a story", over=b)
    c = p.card("turn", dur=4, color="#3A2A40")
    p.text("tilt", "Turned as it moves", over=c, position=(0.3, 0.6), motion={"rotation": [(0, -14)], "x": [(0, 0), (4, 0.2, "linear")], "scale": [(0, 0.8)]})
    p.text("calm", "Standing still", over=c, position=(0.62, 0.3), size=44)
    p.text("cap3", "Come hungry", over=c)
`
const PICTURES = { pic: { kind: 'still', takes: [{ id: 'p1', media_id: 5, media_hash: 'h5', label: 'Stall', marks: {}, width: 320, height: 180, fps: null, duration: null, has_audio: false }] } }
// A video saved before every word was drawn by doodla (rules 5), with the old looks, font files and hand edits.
const OLD = `@production(width=640, height=360, fps=24, background="#101014")
def build(p):
    a = p.card("old-a", dur=1.5, color="#2E4A3A")
    p.text("old-cap", "Every stall has a story", over=a)
    p.text("old-label", "Night market", over=a, style="label", font="PatrickHand-Regular")
    b = p.card("old-b", dur=1.5, color="#EFE7DA")
    p.text("old-title", "Fresh fish", over=b, style="title", look="box", color="#222222", font="Bangers-Regular")
    p.text("old-out", "Open late", over=b, look="outline", align="right")
`
const OLD_EDITS = { overrides: { 'old-cap': { look: 'box', color: '#ffe14d', font: 'LiberationSerif-Bold', size: 1.3, position: [0.5, 0.7] } } }
const OLD_FRAMES = [12, 48]
const VOICE = { line: { kind: 'audio', takes: [{ id: 'v1', media_id: 9, media_hash: 'h9', label: 'Voice', marks: {}, duration: 4,
  has_audio: true, said: 'Every stall has a story worth telling tonight', sound: { lufs: -18, from: 0.3, to: 3.8 } }] } }
const FRAMES = [3, 6, 9, 24, 50, 56]
const python = `
import asyncio, json, os, subprocess, sys, tempfile
from pathlib import Path
from productions.runner import run_program
from productions.render import render_timeline
from productions import frames, graphics, looks

async def main():
    tl = await run_program(program_source=os.environ['PROGRAM'], slots={}, edits=None)
    frames.use_renderer(frames.Renderer(frames.Store(frames.cache_dir()), workers=2))
    jobs = frames.plan_timeline(tl)
    r = frames.renderer()
    r.wait(list(dict.fromkeys(j.key for j in jobs)), 120)
    el = await run_program(program_source=os.environ['ELEMENTS'], slots=json.loads(os.environ['VOICE']), edits=None)
    ejobs = frames.plan_timeline(el)
    r.wait(list(dict.fromkeys(j.key for j in ejobs)), 120)
    names = frames.cache_dir() / 'names.png'
    graphics.font_names(names)
    # The exported file's frames at the times the test looks at, to hold the player to.
    import copy
    out = frames.cache_dir() / 'out.mp4'
    # Only the stretch the test looks at: less work beside the other tests running.
    short = copy.deepcopy(tl)
    short['duration'] = 2.5
    await render_timeline(short, media_paths={}, out_path=out)

    def grab(video, ks, name):
        shots = {}
        for k in ks:
            png = frames.cache_dir() / f'{name}-{k}.png'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(video), '-vf', f'select=eq(n\\,{k})', '-frames:v', '1', str(png)], check=True)
            shots[k] = str(png)
        return shots
    shots = grab(out, json.loads(os.environ['FRAMES']), 'export')
    old = await run_program(program_source=os.environ['OLD'], slots={}, edits=json.loads(os.environ['OLD_EDITS']), rules=5)
    ojobs = frames.plan_timeline(old)
    r.wait(list(dict.fromkeys(j.key for j in ojobs)), 120)
    old_out = frames.cache_dir() / 'old.mp4'
    await render_timeline(copy.deepcopy(old), media_paths={}, out_path=old_out)
    old_shots = grab(old_out, json.loads(os.environ['OLD_FRAMES']), 'old')
    catalog = {"fonts": looks.font_catalog(), "looks": [{"id": k, "name": looks.LOOK_NAMES[k]} for k in looks.LOOKS],
               "gradients": looks.GRADIENTS, "weights": {str(k): v for k, v in looks.WEIGHT_NAMES.items()}}
    print(json.dumps({"timeline": tl, "frames": str(r.store.root), "names": str(names), "catalog": catalog, "exported": shots, "elements": el,
                      "old": old, "old_exported": old_shots}))

asyncio.run(main())
`
let fixture
try {
  // At a low priority: the other browser tests run beside it.
  const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
  fixture = JSON.parse(execFileSync(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], {
    cwd: backend, env: { ...process.env, STIMMA_CACHE_DIR: scratch, PROGRAM, ELEMENTS, VOICE: JSON.stringify(VOICE), FRAMES: JSON.stringify(FRAMES),
    OLD, OLD_EDITS: JSON.stringify(OLD_EDITS), OLD_FRAMES: JSON.stringify(OLD_FRAMES) }, encoding: 'utf8', timeout: 180_000,
  }))
} catch (error) { rmSync(scratch, { recursive: true, force: true }); throw error }
test.after(() => rmSync(scratch, { recursive: true, force: true }))

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionGraphicsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const timeline = fixture.timeline
const textItems = timeline.tracks.find(t => t.id === 'text').items
const keysOf = doc => doc.tracks.find(t => t.id === 'text').items.flatMap(it => [...(it.frames.low || []), ...it.frames.full])
const framePath = key => join(fixture.frames, key.slice(0, 2), `${key}.png`)

// The graphics' video made again by the real backend, with these hand edits, and drawn.
const remake = `
import asyncio, json, os
from productions.runner import run_program
from productions import frames

async def main():
    tl = await run_program(program_source=os.environ['ELEMENTS'], slots=json.loads(os.environ['VOICE']), edits=json.loads(os.environ['EDITS']))
    if os.environ.get('FRAME'):
        # That one frame of the file it makes.
        import subprocess
        from pathlib import Path
        from productions.render import render_timeline
        frames.use_renderer(frames.Renderer(frames.Store(frames.cache_dir()), workers=2))
        await render_timeline(tl, media_paths={5: Path(os.environ['PICTURE'])}, out_path=frames.cache_dir() / (Path(os.environ['OUT']).stem + '.mp4'))
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(frames.cache_dir() / (Path(os.environ['OUT']).stem + '.mp4')), '-vf', f"select=eq(n\\,{os.environ['FRAME']})", '-frames:v', '1', os.environ['OUT']], check=True)
        return
    frames.use_renderer(frames.Renderer(frames.Store(frames.cache_dir()), workers=2))
    frames.renderer().wait(list(dict.fromkeys(j.key for j in frames.plan_timeline(tl))), 120)
    print(json.dumps(tl))

asyncio.run(main())
`
async function remade(edits, group = false, more = {}) {
  const { stdout } = await promisify(execFile)('uv', ['run', '--no-sync', 'python', '-c', remake], {
    cwd: backend, env: { ...process.env, STIMMA_CACHE_DIR: scratch, ELEMENTS: group ? GROUP : ELEMENTS, VOICE: JSON.stringify(group ? PICTURES : VOICE), EDITS: JSON.stringify(edits), ...more }, encoding: 'utf8', timeout: 60_000, maxBuffer: 1 << 26 })
  return more.FRAME ? null : JSON.parse(stdout)
}
/** The picture on top in GROUP: a stall, sharp enough to see where its edges are. */
const picture = join(scratch, 'stall.png')
/** One frame of the file the real backend makes of GROUP with these edits. */
async function exportedFrame(edits, frame) {
  const out = join(scratch, `group-${frame}-${Object.keys(edits.overrides).length}.png`)
  await remade(edits, true, { FRAME: String(frame), PICTURE: picture, OUT: out })
  return out
}

async function boot(t, { width = 1180, height = 760, held = true, doc = timeline, live = false, phone = false, group = false, saved = {} } = {}) {
  let allKeys = keysOf(doc)
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: width + 40, height: height + 40 }, colorScheme: 'dark', ...(phone ? { hasTouch: true, isMobile: true } : {}) })
  page.setDefaultTimeout(10000)
  const calls = { doc, timeline: [], answered: 0, status: [], frames: 0 }
  // Nothing is drawn until the test lets the frames out.
  const gate = { open: !held }
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<meta name="viewport" content="width=device-width, initial-scale=1"><div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    if (/^\/api\/productions\/media\/\d+\/timeline$/.test(path)) {
      calls.timeline.push(request.postDataJSON().edits)
      if (live) {
        // Over what the version was saved with, as the server has it.
        const { overrides, ...rest } = request.postDataJSON().edits
        const ids = [...new Set([...Object.keys(saved), ...Object.keys(overrides)])]
        calls.doc = await remade({ ...rest, overrides: Object.fromEntries(ids.map(id => [id, { ...saved[id], ...overrides[id] }])) }, group)
        allKeys = keysOf(calls.doc)
      }
      calls.answered++
      return route.fulfill({ json: { ok: true, timeline: calls.doc } })
    }
    if (path === '/api/productions/frames/status') {
      const body = request.postDataJSON()
      calls.status.push(body)
      const ready = gate.open ? allKeys.slice(body.since) : []
      return route.fulfill({ json: { known: true, ready, next: body.since + ready.length, total: allKeys.length, failed: [] } })
    }
    const frame = path.match(/^\/api\/productions\/frame\/([0-9a-f]{32})\.png$/)
    if (frame) {
      calls.frames++
      return route.fulfill({ contentType: 'image/png', body: readFileSync(framePath(frame[1])) })
    }
    if (path === '/api/productions/fonts') return route.fulfill({ json: fixture.catalog })
    if (path === '/api/productions/fonts/names.png') return route.fulfill({ contentType: 'image/png', body: readFileSync(fixture.names) })
    if (path === '/api/productions/assets/1/draft') return route.fulfill({ json: method === 'GET' ? { edits: { overrides: {}, takes: {}, params: {} } } : {} })
    if (/^\/api\/productions\/media\/\d+\/program$/.test(path)) return route.fulfill({ json: { filename: 'video.py', source: PROGRAM } })
    if (/^\/api\/productions\/media\/\d+\/frames$/.test(path)) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' })
    if (group && /\/media\/5\/(file|thumbnail)$/.test(path)) return route.fulfill({ contentType: 'image/png', body: readFileSync(picture) })
    if (path.endsWith('/markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://production-graphics.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  await expect(page.getByTestId('production-stage')).toBeVisible()
  await page.getByTestId('production-edit').click()
  await expect(page.locator(`[data-item="${doc.tracks.find(tr => tr.id === 'text').items[0].id}"]`)).toBeVisible()
  return { page, calls, gate }
}

const item = id => textItems.find(it => it.id === id)

/** The drawn element's picture on the stage, and where it sits as fractions of the picture. */
async function drawnAt(page, id) {
  return page.evaluate(({ id }) => {
    const viewer = document.querySelector('[data-testid="production-viewer"]')
    const imgs = [...viewer.querySelectorAll('img')].filter(img => img.src.includes('/api/productions/frame/'))
    const sb = viewer.getBoundingClientRect()
    return imgs.map(img => {
      const b = img.getBoundingClientRect()
      const key = img.src.match(/frame\/([0-9a-f]{32})/)[1]
      return { key, opacity: Number(getComputedStyle(img.parentElement).opacity), x: (b.x - sb.x) / sb.width, y: (b.y - sb.y) / sb.height, w: b.width / sb.width, h: b.height / sb.height }
    }).filter(d => d.opacity > 0)
  }, { id })
}

test('drawn words wait without stalling, then show the frames the export uses', { timeout: 120000 }, async t => {
  const { page, calls, gate } = await boot(t)
  // Nothing drawn yet: the editor plays on, the item shows how far along its frames are.
  await page.locator('[data-item="maya"]').click()
  await expect(page.locator('[data-item="name"] [data-drawing]')).toBeVisible()
  assert.deepEqual(await drawnAt(page, 'name'), [])
  await expect.poll(() => calls.status.length).toBeGreaterThan(1)
  gate.open = true
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 15000 })
  await expect.poll(async () => (await drawnAt(page, 'name')).length).toBe(1)
  const shown = (await drawnAt(page, 'name'))[0]
  const title = item('name')
  // The full-size frame, where the frame's rect says, the same pixels the export overlays.
  assert.equal(shown.key, title.frames.full[0])
  const r = title.frames.rect
  assert.ok(Math.abs(shown.x - r.x / 1280) < 0.004 && Math.abs(shown.w - r.w / 1280) < 0.004, JSON.stringify({ shown, r }))
  assert.ok(Math.abs(shown.y - r.y / 720) < 0.006 && Math.abs(shown.h - r.h / 720) < 0.006)
})

test('each look in the editor, and its settings in the panel', { timeout: 180000 }, async t => {
  const { page, calls } = await boot(t, { held: false })
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 15000 })
  for (const it of textItems) {
    await page.locator(`[data-item="${it.id}"]`).click()
    await expect.poll(async () => (await drawnAt(page, it.id)).some(d => it.frames.full.includes(d.key))).toBe(true)
    await page.waitForTimeout(150)
    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true })
      await page.getByTestId('production-viewer').screenshot({ path: join(SHOTS, `title-${it.id}.png`) })
    }
  }
  // The panel: the look to start from, fonts by kind (each name in its own font), and the parts.
  await page.locator('[data-item="title"]').click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const look = page.getByTestId('production-look')
  await expect(look.locator('[data-look="neon"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(look.locator('[data-font="Inter"]')).toBeVisible()
  await expect(look.locator('[data-part="Glow"]')).toBeVisible()
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'editor-panel.png') })
  // How it moves: its way in and out, and its keyframes.
  const moving = page.getByTestId('production-motion')
  await expect(moving.locator('[data-enter="pop"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(moving.locator('[data-exit="slide"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByTestId('production-keys')).toHaveCount(0)
  await page.getByTestId('production-keyframes').click()
  await moving.locator('[data-prop="rotation"]').click()
  await expect(moving.locator('[data-key]')).toHaveCount(2)
  if (SHOTS) {
    await moving.scrollIntoViewIfNeeded()
    await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'editor-motion.png') })
  }
  await moving.locator('[data-enter="words"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.motion?.enter?.kind).toBe('words')
  await look.locator('[data-look="pill"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.look).toBe('pill')
  await look.getByRole('button', { name: 'Display', exact: true }).click()
  await look.locator('[data-font="Playfair Display"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.style?.font).toBe('Playfair Display')
  await look.locator('[data-part="Outline"] [role="switch"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.style?.stroke).toEqual({})
  await look.getByRole('button', { name: 'Set a word apart' }).click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.style?.emphasis?.[0]?.words).toBe('Night')
})

/** How much of what the player shows is far from a picture, in percent. */
const farOff = (page, png) => differenceFrom(page, png, 60)

/** Mean brightness difference (0..255) between what the player shows and a picture, at the player's size; with `far`, the percentage further off than that. */
async function differenceFrom(page, png, far = 0) {
  const shot = await page.getByTestId('production-viewer').screenshot()
  const stageBox = await page.evaluate(() => {
    const b = document.querySelector('[data-testid="production-viewer"]').getBoundingClientRect()
    return { x: 0, y: 0, w: b.width, h: b.height, dpr: window.devicePixelRatio }
  })
  return page.evaluate(async ({ a, b, box, far }) => {
    const load = async b64 => createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
    const [shotImg, want] = await Promise.all([load(a), load(b)])
    const w = Math.round(box.w * box.dpr)
    const h = Math.round(box.h * box.dpr)
    const grab = (img, sx, sy, sw, sh) => {
      const c = new OffscreenCanvas(w, h)
      const g = c.getContext('2d')
      g.drawImage(img, sx, sy, sw, sh, 0, 0, w, h)
      return g.getImageData(0, 0, w, h).data
    }
    const p = grab(shotImg, box.x * box.dpr, box.y * box.dpr, w, h)
    const q = grab(want, 0, 0, want.width, want.height)
    let sum = 0
    for (let i = 0; i < p.length; i += 4) {
      const l1 = 0.299 * p[i] + 0.587 * p[i + 1] + 0.114 * p[i + 2]
      const l2 = 0.299 * q[i] + 0.587 * q[i + 1] + 0.114 * q[i + 2]
      sum += far ? (Math.abs(l1 - l2) > far ? 100 : 0) : Math.abs(l1 - l2)
    }
    return sum / (p.length / 4)
  }, { a: shot.toString('base64'), b: readFileSync(png).toString('base64'), box: stageBox, far })
}

test('a moving title in the player is the exported frame', { timeout: 180000 }, async t => {
  const { page } = await boot(t, { held: false })
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 15000 })
  // A shot selected, not the words: their outline would be drawn over them.
  await page.locator('[data-item="night"]').click()
  for (const k of FRAMES) {
    await page.keyboard.press('Home')
    for (let i = 0; i < k; i++) await page.keyboard.press('ArrowRight')
    await expect.poll(async () => (await page.getByTestId('production-time').innerText()).split('/')[0].trim()).toBe(clock(k / 24))
    await page.waitForTimeout(250)
    const d = await differenceFrom(page, fixture.exported[k])
    if (SHOTS && k === 6) await page.getByTestId('production-viewer').screenshot({ path: join(SHOTS, 'moving-title-player.png') })
    t.diagnostic(`frame ${k}: ${d.toFixed(2)}`)
    assert.ok(d < 4, `frame ${k}: the player differs from the file by ${d.toFixed(2)} on average`)
  }
})

test('a video saved before every word was drawn by doodla plays and exports its words the same', { timeout: 180000 }, async t => {
  const doc = fixture.old
  const words = Object.fromEntries(doc.tracks.find(tr => tr.id === 'text').items.map(i => [i.id, i]))
  // The old looks, font files and colors, mapped onto doodla's.
  assert.deepEqual(Object.values(words).map(i => [i.id, i.draw, i.look, i.look_style.font]), [
    ['old-cap', 'doodla', 'pill', 'Liberation Serif'], ['old-label', 'doodla', 'plain', 'Patrick Hand'],
    ['old-title', 'doodla', 'pill', 'Bangers'], ['old-out', 'doodla', 'outline', 'Liberation Sans']])
  assert.equal(words['old-cap'].look_style.fill, '#FFE14D')
  const { page } = await boot(t, { held: false, doc })
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 15000 })
  await page.locator('[data-item="old-a"]').click()
  for (const k of OLD_FRAMES) {
    await page.keyboard.press('Home')
    for (let i = 0; i < k; i++) await page.keyboard.press('ArrowRight')
    await expect.poll(async () => (await page.getByTestId('production-time').innerText()).split('/')[0].trim()).toBe(clock(k / 24))
    await page.waitForTimeout(250)
    const d = await differenceFrom(page, fixture.old_exported[k])
    if (SHOTS) await page.getByTestId('production-viewer').screenshot({ path: join(SHOTS, `old-video-player-${k}.png`) })
    t.diagnostic(`old video, frame ${k}: ${d.toFixed(2)}`)
    assert.ok(d < 4, `frame ${k}: the player differs from the file by ${d.toFixed(2)} on average`)
  }
})

function clock(t) {
  const m = Math.floor(t / 60)
  const s = t - m * 60
  return `${m}:${s.toFixed(2).padStart(5, '0')}`
}

test('graphics of every kind in the editor, and their settings', { timeout: 180000 }, async t => {
  const doc = fixture.elements
  const { page, calls } = await boot(t, { held: false, doc })
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
  // Each card well after its graphics came in (the captions twice: two of their pages).
  const startOf = id => doc.tracks.find(tr => tr.id === 'V1').items.find(i => i.id === id).start
  const shots = [['explain', 2.0], ['promo', 2.4], ['words', 1.2], ['words', 3.4], ['open', 2.2], ['quote', 2.4], ['chapter', 2.0], ['end', 1.8]]
    .map(([id, dt]) => [id, Math.round((startOf(id) + dt) * 10) / 10])
  for (const [card, at] of shots) {
    await page.locator(`[data-item="${card}"]`).click()
    await page.keyboard.press('Home')
    await page.keyboard.press('ArrowRight')
    for (let i = 0; i < Math.floor(at); i++) await page.keyboard.press('Shift+ArrowRight')
    for (let i = 0; i < Math.round((at - Math.floor(at)) * 24) - 1; i++) await page.keyboard.press('ArrowRight')
    await page.waitForTimeout(300)
    if (SHOTS) await page.getByTestId('production-viewer').screenshot({ path: join(SHOTS, `graphics-${card}-${at}.png`) })
  }
  // Stacked in timeline order, as the export lays them: the panel under the arrow under the circle.
  await page.locator('[data-item="explain"]').click()
  await page.keyboard.press('Home')
  await page.keyboard.press('Shift+ArrowRight')
  await page.keyboard.press('Shift+ArrowRight')
  await page.waitForTimeout(300)
  const order = await page.evaluate(keys => {
    const imgs = [...document.querySelectorAll('[data-testid="production-viewer"] img')]
    return keys.map(k => { const img = imgs.find(i => i.src.includes(k)); return img ? Number(img.parentElement.style.zIndex) : null })
  }, ['panel', 'point', 'ring'].map(id => doc.tracks.find(tr => tr.id === 'text').items.find(i => i.id === id).frames.full.at(-1)))
  assert.ok(order.every(z => z != null) && order[0] < order[1] && order[1] < order[2], JSON.stringify(order))
  // A template's parts are ordinary items, each changed on its own.
  await page.locator('[data-item="q-quote"]').click()
  await expect(page.getByTestId('production-part-of')).toHaveText('Part of the quote')
  // Each graphic has its own settings in the panel, and moves like words do.
  await page.locator('[data-item="point"]').click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const panel = page.getByTestId('production-element')
  await expect(panel).toHaveAttribute('data-type', 'arrow')
  await expect(page.getByTestId('production-motion').locator('[data-enter="draw"]')).toHaveAttribute('aria-pressed', 'true')
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'graphics-panel-arrow.png') })
  await panel.getByRole('button', { name: 'Point the other way' }).click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.point?.element?.start).toEqual(doc.tracks.find(tr => tr.id === 'text').items.find(i => i.id === 'point').element.end)
  await page.locator('[data-item="ring"]').click()
  await expect(panel).toHaveAttribute('data-type', 'callout')
  await panel.locator('[data-callout="bracket"]').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.ring?.element?.kind).toBe('bracket')
  // The lower third's words have a look, like any text.
  await page.locator('[data-item="who"]').click()
  await expect(page.getByTestId('production-look')).toBeVisible()
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'graphics-panel-lower-third.png') })
})

test('a template is removed whole, in one step, or one part of it', { timeout: 120000 }, async t => {
  const doc = fixture.elements
  const { page, calls } = await boot(t, { held: false, doc })
  const parts = doc.tracks.find(tr => tr.id === 'text').items.filter(i => i.template?.id === 'q').map(i => i.id)
  assert.deepEqual(parts, ['q-marks', 'q-quote', 'q-by'])
  const hidden = () => Object.entries(calls.timeline.at(-1)?.overrides || {}).filter(([, o]) => o.hidden).map(([id]) => id).sort()
  // Its menu offers both; Delete takes the whole quote.
  await page.locator('[data-item="q-quote"]').click({ button: 'right' })
  await expect(page.getByText('Remove the whole quote')).toBeVisible()
  await expect(page.getByText('Remove just this part')).toBeVisible()
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'template-remove-menu.png') })
  await page.keyboard.press('Escape')
  await page.locator('[data-item="q-quote"]').click()
  await page.keyboard.press('Delete')
  await expect.poll(hidden).toEqual([...parts].sort())
  // One undo puts every part back.
  await page.keyboard.press('Control+z')
  await expect.poll(hidden).toEqual([])
  // Just this part.
  await page.locator('[data-item="q-marks"]').click({ button: 'right' })
  await page.getByText('Remove just this part').click()
  await expect.poll(hidden).toEqual(['q-marks'])
})

test('whatever is typed is in what is saved, field by field, however soon', { timeout: 120000 }, async t => {
  const { page } = await boot(t, { held: false, doc: fixture.elements })
  const saved = []
  await page.route('**/api/productions/media/*/revision', route => { saved.push(route.request().postDataJSON().edits); return route.fulfill({ status: 500, json: { detail: 'not here' } }) })
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const type = async (field, words) => { await field.click(); await page.keyboard.press('Control+a'); await page.keyboard.type(words) }
  const field = name => page.getByRole('textbox', { name, exact: true })
  const save = async (press = false) => {
    // Not by a press: nothing leaves the field first.
    const n = saved.length
    if (press) await page.getByTestId('production-save').click()
    else await page.evaluate(() => document.querySelector('[data-testid="production-save"]').click())
    await expect.poll(() => saved.length).toBe(n + 1)
    await expect(page.getByTestId('production-save')).toBeEnabled()
    return saved.at(-1).overrides
  }
  // Two fields of one part, one right after the other.
  await page.locator('[data-item="who"]').click()
  await type(field('Name'), 'Ana Reyes')
  await type(field('What they do'), 'Chef')
  let ov = await save()
  assert.deepEqual([ov.who.element.name, ov.who.element.role], ['Ana Reyes', 'Chef'])
  await page.locator('[data-item="count"]').click()
  await type(field('Before the number'), '€')
  await type(field('After the number'), ' sold')
  ov = await save()
  assert.deepEqual([ov.count.element.prefix, ov.count.element.suffix], ['€', ' sold'])
  // A number typed into a value, and then a press somewhere else.
  await page.getByRole('button', { name: /^12,500$/ }).click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type('900')
  const away = await page.getByTestId('production-time').boundingBox()
  await page.mouse.click(away.x + 5, away.y + 5)
  ov = await save(true)
  assert.equal(ov.count.element.end, 900)
})

test('words set apart are typed key by key, and emptied they are let go of', { timeout: 60000 }, async t => {
  const { page, calls } = await boot(t, { held: false })
  await page.locator('[data-item="quote"]').click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  const words = page.getByRole('textbox', { name: 'Words that stand out' })
  await words.click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type('out loud')
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.quote?.style?.emphasis?.[0]?.words).toBe('out loud')
  // Emptied to be typed anew, they are still there; left empty, they are gone.
  await words.click()
  await page.keyboard.press('Control+a')
  await page.keyboard.press('Backspace')
  await expect(words).toHaveCount(1)
  await page.getByTestId('production-time').click()
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.quote?.style?.emphasis).toEqual([])
})

/** Drag from the middle of one place to (dx, dy) further, with a look at it before it is let go. */
async function drag(page, locator, dx, dy, held = null) {
  const b = await locator.boundingBox()
  const [x, y] = [b.x + b.width / 2, b.y + b.height / 2]
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x + dx / 2, y + dy / 2)
  await page.mouse.move(x + dx, y + dy)
  await held?.()
  await page.mouse.up()
}

test('graphics and words are pulled to their size on the picture', { timeout: 180000 }, async t => {
  const { page, calls } = await boot(t, { held: false, doc: fixture.elements, live: true })
  const drawnItem = id => calls.doc.tracks.find(tr => tr.id === 'text').items.find(i => i.id === id)
  const grip = id => page.locator(`[data-grip="${id}"]`)
  const outline = page.getByTestId('production-text-outline')
  const view = await page.getByTestId('production-viewer').boundingBox()
  const k = 960 / view.width
  const shoot = name => SHOTS && page.getByTestId('production-viewer').screenshot({ path: join(SHOTS, `resize-${name}.png`) })
  const settled = async n => { await expect.poll(() => calls.timeline.length, { timeout: 15000 }).toBeGreaterThan(n); await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 }) }
  const select = async id => {
    await page.locator(`[data-item="${id}"]`).click()
    await expect(page.locator('[data-grip]').first()).toBeVisible()
  }
  const near = (got, want, what, by = 2.5) => ['x', 'y', 'w', 'h'].forEach(p => assert.ok(Math.abs(got[p] - want[p]) < by, `${what}: ${JSON.stringify(got)} is not ${JSON.stringify(want)}`))
  /** Pull it, and hold what the real program makes of that to where it was let go. */
  async function pull(id, at, dx, dy, want, by = 4) {
    await select(id)
    // A circle goes round its box: what is seen of it is larger.
    const seenOf = () => { const [b, round] = [drawnItem(id).image.bbox, drawnItem(id).element?.kind === 'circle']; const [w, h] = round ? [b.w * 1.24, b.h * 1.32] : [b.w, b.h]; return { x: b.x + (b.w - w) / 2, y: b.y + (b.h - h) / 2, w, h } }
    const before = seenOf()
    let seen = null
    const n = calls.timeline.length
    await drag(page, grip(at), dx, dy, async () => { seen = await outline.boundingBox(); await shoot(`${id}-held`) })
    await expect.poll(() => JSON.stringify(seenOf()) !== JSON.stringify(before), { timeout: 15000 }).toBe(true)
    await settled(n)
    await shoot(id)
    const made = seenOf()
    near(made, want(before), id, by)
    // On screen it was where it landed.
    near({ x: (seen.x - view.x) * k, y: (seen.y - view.y) * k, w: seen.width * k, h: seen.height * k }, made, `${id} while it was held`, by)
    return before
  }
  // A circle, wider only; then from its corner, both ways.
  await pull('ring', 'right', 60, 0, b => ({ ...b, w: b.w + 60 * k }))
  await pull('ring', 'top-left', -40, -30, b => ({ x: b.x - 40 * k, y: b.y - 30 * k, w: b.w + 40 * k, h: b.h + 30 * k }))
  // One undo takes one pull back.
  const n = calls.timeline.length
  await page.keyboard.press('Control+z')
  await settled(n)
  assert.equal(calls.timeline.at(-1).overrides.ring.element.box[1], 0.42)
  // It is taken hold of by its line, outside the box it goes round.
  await page.locator('[data-item="explain"]').click()
  const r = drawnItem('ring').image.bbox
  await page.mouse.click(view.x + (r.x + r.w / 2) / k, view.y + (r.y - r.h * 0.15) / k)
  await expect(page.locator('[data-grip="top"]')).toBeVisible()
  // An arrow, by its tip.
  await page.locator('[data-item="point"]').click()
  await expect(grip('end')).toBeVisible()
  await expect(grip('top-left')).toHaveCount(0)
  await drag(page, grip('end'), 80, -90, () => shoot('arrow-held'))
  await expect.poll(() => drawnItem('point').element.end[0], { timeout: 15000 }).toBeGreaterThan(0.55)
  const { start, end } = drawnItem('point').element
  assert.deepEqual(start, [0.18, 0.82])
  assert.ok(Math.abs(end[0] - 0.52 - 80 / view.width) < 0.004 && Math.abs(end[1] - 0.52 + 90 / view.height) < 0.004, JSON.stringify(end))
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
  await shoot('arrow')
  // A spotlight, whose picture is the whole frame's; a bar; an icon and a lower third as a whole.
  await pull('spot', 'bottom-right', -70, -60, b => ({ ...b, w: b.w - 70 * k, h: b.h - 60 * k }))
  await pull('bar', 'left', 50, 0, b => ({ ...b, x: b.x + 50 * k, w: b.w - 50 * k }))
  await pull('ok', 'bottom-left', -40, 40, b => { const g = (b.w + 40 * k) / b.w; const h = Math.max(g, (b.h + 40 * k) / b.h); return { x: b.x + b.w - b.w * h, y: b.y, w: b.w * h, h: b.h * h } })
  await pull('who', 'top-right', 60, 0, b => { const g = (b.w + 60 * k) / b.w; return { x: b.x, y: b.y + b.h - b.h * g, w: b.w * g, h: b.h * g } })
  await pull('count', 'bottom-right', 60, 0, b => { const g = (b.w + 60 * k) / b.w; return { ...b, w: b.w * g, h: b.h * g } })
  await pull('t-title', 'top-left', -60, 0, b => { const g = (b.w + 60 * k) / b.w; return { x: b.x + b.w - b.w * g, y: b.y + b.h - b.h * g, w: b.w * g, h: b.h * g } })
  // Larger than its lines may be wide, words stay on their line. (Its font is a little narrower when large.)
  await pull('t-subtitle', 'bottom-right', 400, 0, b => { const g = (b.w + 400 * k) / b.w; return { ...b, w: b.w * g, h: b.h * g } }, 40)
  assert.ok(drawnItem('t-subtitle').image.bbox.w > 0.9 * 960)
  // Turned, scaled and on its way somewhere, it is pulled as it is seen: the corner across stays.
  await select('tilt')
  const spotOf = async id => { const b = await grip(id).boundingBox(); return [b.x + b.width / 2, b.y + b.height / 2] }
  const close = (a, b, what) => assert.ok(Math.hypot(a[0] - b[0], a[1] - b[1]) < 4, `${what}: ${a} is not ${b}`)
  const [tl, br] = [await spotOf('top-left'), await spotOf('bottom-right')]
  assert.ok(Math.abs(Math.atan2(br[1] - tl[1], br[0] - tl[0])) > 0.05)
  const size = drawnItem('tilt').size
  await drag(page, grip('bottom-right'), 70, -14, () => shoot('tilt-held'))
  await expect.poll(() => drawnItem('tilt').size > size, { timeout: 15000 }).toBe(true)
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
  await shoot('tilt')
  close(await spotOf('top-left'), tl, 'the corner across')
  // Another thing pulled while the one before is still on its way: neither stays as it was held.
  await page.locator('[data-item="point"]').click()
  const sent = calls.timeline.length
  await drag(page, grip('start'), 20, -20)
  await page.locator('[data-item="ring"]').click()
  await drag(page, grip('right'), 30, 0)
  await settled(sent)
  await expect.poll(() => drawnItem('ring').element.box[2] > 0.25 && drawnItem('point').element.start[0] > 0.19, { timeout: 15000 }).toBe(true)
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
  await expect.poll(async () => (await drawnAt(page, 'point')).some(p => drawnItem('point').frames.full.includes(p.key))).toBe(true)
  // Gone from the picture while it is pulled, it goes back and nothing is changed.
  await select('bar')
  const quiet = calls.timeline.length
  await drag(page, grip('right'), 60, 0, async () => { await page.keyboard.press('Home'); await expect(page.locator('[data-grip]')).toHaveCount(0) })
  // Back at it, it is as it was.
  await page.locator('[data-item="explain"]').click()
  await select('bar')
  await page.waitForTimeout(200)
  assert.equal(calls.timeline.length, quiet)
  assert.ok(await page.evaluate(() => ![...document.querySelectorAll('[data-testid="production-viewer"] img')].some(i => /scale\((?!1, 1\))/.test(i.parentElement.style.transform))))
  // Moved, it goes where it is dragged and no further.
  await select('who')
  const at = { ...drawnItem('who').image.bbox }
  await drag(page, outline, 50, -40)
  await expect.poll(() => drawnItem('who').image.bbox.x !== at.x, { timeout: 15000 }).toBe(true)
  near(drawnItem('who').image.bbox, { ...at, x: at.x + 50 * k, y: at.y - 40 * k }, 'moved')
  // The panel puts a pulled box back.
  await select('ring')
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  if (SHOTS) await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'resize-editor.png') })
  // Its size is pulled on the picture, not set in the panel.
  await expect(page.getByTestId('production-graphic').getByRole('slider', { name: 'Size' })).toHaveCount(0)
  await expect(page.getByTestId('production-graphic').getByText('Resized by hand')).toBeVisible()
  if (SHOTS) { await page.getByText('Resized by hand').scrollIntoViewIfNeeded(); await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'resize-panel.png') }) }
  await page.getByTestId('production-graphic').getByRole('button', { name: 'Back to the original size' }).click()
  await expect.poll(() => calls.timeline.at(-1).overrides.ring).toBe(undefined)
})

test('the Add menu has five kinds of thing, and shows what words and graphics there are', { timeout: 60000 }, async t => {
  const { page, calls } = await boot(t, { held: false, doc: fixture.elements })
  const menu = page.getByTestId('production-add-menu')
  const added = () => Object.values(calls.timeline.at(-1)?.added || {}).at(-1)
  const shoot = name => SHOTS && page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, `add-${name}.png`) })
  await page.locator('[data-item="explain"]').click()
  await page.getByTestId('production-add').click()
  await expect(menu.getByRole('button')).toHaveText(['Clips and pictures…', 'Picture-in-picture…', 'Text', 'Graphics', 'Music and sound'])
  await shoot('menu')
  await menu.getByRole('button', { name: 'Text' }).click()
  await expect(menu.locator('[data-add] > span')).toHaveText(['Text', 'Captions', 'Title and subtitle', 'Chapter title', 'Lower third', 'Quote', 'End screen'])
  await shoot('text')
  // Escape goes back, then out.
  await page.keyboard.press('Escape')
  await menu.getByRole('button', { name: 'Graphics' }).click()
  await expect(menu.locator('[data-add] > span')).toHaveText(['Arrow', 'Circle', 'Highlight', 'Spotlight', 'Shape', 'Counter'])
  await shoot('graphics')
  await menu.locator('[data-add="spotlight"]').click()
  await expect(menu).toHaveCount(0)
  await expect.poll(added).toEqual({ kind: 'graphic', type: 'callout', settings: { kind: 'spotlight', box: [0.35, 0.3, 0.3, 0.4] }, over: 'explain' })
  await page.getByTestId('production-add').click()
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)
})

test('on a phone, graphics are pulled by touch and the Add menu fits', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { width: 390, height: 700, held: false, doc: fixture.elements, live: true, phone: true })
  const shoot = name => SHOTS && page.screenshot({ path: join(SHOTS, `phone-${name}.png`) })
  await page.locator('[data-item="spot"]').tap()
  await expect(page.locator('[data-grip="bottom-right"]')).toBeVisible()
  await shoot('spotlight')
  const b = await page.locator('[data-grip="bottom-right"]').boundingBox()
  assert.ok(b.width > 43.9 && b.height > 43.9, JSON.stringify(b))
  const cdp = await page.context().newCDPSession(page)
  const [x, y] = [b.x + b.width / 2, b.y + b.height / 2]
  const touch = (type, dx = 0) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: type === 'touchEnd' ? [] : [{ x: x + dx, y: y + dx }] })
  await touch('touchStart')
  for (const dx of [8, 16, 24]) await touch('touchMove', dx)
  await touch('touchEnd')
  await expect.poll(() => calls.doc.tracks.find(tr => tr.id === 'text').items.find(i => i.id === 'spot').element.box[2], { timeout: 15000 }).toBeGreaterThan(0.42)
  await page.getByTestId('production-add').tap()
  await page.getByTestId('production-add-menu').getByRole('button', { name: 'Graphics' }).tap()
  const m = await page.getByTestId('production-add-menu').boundingBox()
  await page.waitForTimeout(300)
  await shoot('add')
  assert.ok(m.x >= 0 && m.x + m.width <= 430 && m.y >= 0 && m.y + m.height <= 740, JSON.stringify(m))
})

// ---- several things as one -------------------------------------------------------------------------

async function bootGroup(t, { saved = {}, ...more } = {}) {
  execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=320x180:rate=1', '-frames:v', '1', picture])
  const { page, calls } = await boot(t, { held: false, doc: await remade({ overrides: saved, takes: {}, params: {} }, true), live: true, group: true, saved, ...more })
  await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
  const view = await page.getByTestId('production-viewer').boundingBox()
  const k = 960 / view.width
  const all = () => calls.doc.tracks.flatMap(tr => tr.items)
  const box = id => { const i = all().find(x => x.id === id); return { ...(i.image?.bbox || i.box) } }
  return {
    page, calls, view, k, box,
    item: id => all().find(x => x.id === id),
    outline: page.getByTestId('production-group-outline'),
    grip: id => page.locator(`[data-grip="${id}"]`),
    shoot: name => SHOTS && page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, `group-${name}.png`) }),
    /** Where a place in the video is on the page. */
    at: (x, y) => [view.x + x / k, view.y + y / k],
    middleOf: id => { const b = box(id); return [view.x + (b.x + b.w / 2) / k, view.y + (b.y + b.h / 2) / k] },
    /** Which are picked, as the strip shows it. */
    picked: () => page.locator('[data-item][aria-pressed="true"]').evaluateAll(els => els.map(e => e.dataset.item).sort()),
    settled: async n => {
      await expect.poll(() => calls.timeline.length, { timeout: 15000 }).toBeGreaterThan(n)
      await expect.poll(() => calls.answered === calls.timeline.length, { timeout: 15000 }).toBe(true)
      await page.waitForTimeout(150)
      await expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 20000 })
    },
  }
}
const nearBox = (got, want, what, by = 3) => ['x', 'y', 'w', 'h'].forEach(p => assert.ok(Math.abs(got[p] - want[p]) < by, `${what}: ${JSON.stringify(got)} is not ${JSON.stringify(want)}`))
/** Its middle where it should be, and its size within what letters drawn in whole pixels allow. */
const nearGrown = (got, want, what, by = 2) => {
  assert.ok(Math.abs(got.x + got.w / 2 - want.x - want.w / 2) < by && Math.abs(got.y + got.h / 2 - want.y - want.h / 2) < by && Math.abs(got.w - want.w) < 1 + want.w * 0.03 && Math.abs(got.h - want.h) < 1.5 + want.h * 0.03,
    `${what}: ${JSON.stringify(got)} is not ${JSON.stringify(want)}`)
}
const grownFrom = (b, [ax, ay], g) => ({ x: ax + (b.x - ax) * g, y: ay + (b.y - ay) * g, w: b.w * g, h: b.h * g })
const around = boxes => { const [x, y] = [Math.min(...boxes.map(b => b.x)), Math.min(...boxes.map(b => b.y))]; return { x, y, w: Math.max(...boxes.map(b => b.x + b.w)) - x, h: Math.max(...boxes.map(b => b.y + b.h)) - y } }

test('a title with its line and subtitle is picked, moved and sized as one thing', { timeout: 120000 }, async t => {
  const { page, calls, k, box, item, outline, grip, shoot, middleOf, at, picked, settled } = await bootGroup(t)
  const WORDS = ['t-title', 't-rule', 't-subtitle']
  const WHOLE = ['t-background', ...WORDS].sort()
  const boxes = () => Object.fromEntries(WORDS.map(id => [id, box(id)]))
  const clip = () => page.getByTestId('production-selected-name')
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  // On the strip a part is a part.
  await page.locator('[data-item="t-title"]').click()
  await expect.poll(picked).toEqual(['t-title'])
  await page.mouse.click(...middleOf('t-title'))
  await expect.poll(picked).toEqual(WHOLE)
  await page.locator('[data-item="open"]').click()
  // On the picture any part of it is all of it; its backdrop is not in the outline.
  await page.mouse.click(...middleOf('t-subtitle'))
  await expect.poll(picked).toEqual(WHOLE)
  await expect(clip()).toHaveText('Title and subtitle')
  await expect(page.locator('[data-grip]')).toHaveCount(4)
  await shoot('template')
  // Dragged by its thin line's neighbor, all of it goes by the same amount, and what is seen is what is made.
  let before = boxes()
  let n = calls.timeline.length
  let held = null
  await page.mouse.move(...middleOf('t-title'))
  await page.mouse.down()
  const [x, y] = middleOf('t-title')
  await page.mouse.move(x - 40, y + 20)
  await page.mouse.move(x - 80, y + 40)
  held = await outline.boundingBox()
  await page.mouse.up()
  await settled(n)
  for (const id of WORDS) nearBox(box(id), { ...before[id], x: before[id].x - 80 * k, y: before[id].y + 40 * k }, id, 2)
  assert.deepEqual(item('t-background').element.box, [0, 0, 1, 1])
  assert.equal(calls.timeline.length, n + 1)
  const back = await outline.boundingBox()
  nearBox({ x: held.x, y: held.y, w: held.width, h: held.height }, { x: back.x, y: back.y, w: back.width, h: back.height }, 'the outline while it was held', 2)
  // One step back undoes all of it.
  n = calls.timeline.length
  await page.keyboard.press('Control+z')
  await settled(n)
  for (const id of WORDS) nearBox(box(id), before[id], id, 0.1)
  // Pulled by a corner, everything grows about the one across.
  for (const [corner, dx] of [['bottom-right', 90], ['top-left', 120]]) {
    before = boxes()
    n = calls.timeline.length
    const all = around(Object.values(before))
    await drag(page, grip(corner), dx, 0, () => shoot(`template-${corner}-held`))
    await settled(n)
    const g = (all.w + (corner === 'top-left' ? -1 : 1) * dx * k) / all.w
    const about = corner === 'top-left' ? [all.x + all.w, all.y + all.h] : [all.x, all.y]
    for (const id of WORDS) nearGrown(box(id), grownFrom(before[id], about, g), `${id} from the ${corner}`)
    await shoot(`template-${corner}`)
  }
  // Taken hold of where none of it is, between its words, it still goes.
  before = boxes()
  n = calls.timeline.length
  const gap = [before['t-title'].x + 6, before['t-rule'].y + before['t-rule'].h + 4]
  await page.mouse.move(...at(...gap))
  await page.mouse.down()
  await page.mouse.move(at(...gap)[0] + 30, at(...gap)[1] - 10, { steps: 3 })
  await page.mouse.up()
  await settled(n)
  nearBox(box('t-rule'), { ...before['t-rule'], x: before['t-rule'].x + 30 * k, y: before['t-rule'].y - 10 * k }, 'the line', 2)
  // Escape puts it back, still picked, and nothing is sent.
  n = calls.timeline.length
  before = boxes()
  await drag(page, grip('bottom-right'), -100, 0, async () => { await page.keyboard.press('Escape') })
  await page.waitForTimeout(300)
  assert.equal(calls.timeline.length, n)
  assert.deepEqual(await picked(), WHOLE)
  // The panel has no size to slide, and one way back for all of it.
  const panel = page.getByTestId('production-selection')
  await expect(panel.getByRole('slider', { name: 'Size', exact: true })).toHaveCount(0)
  await expect(page.getByTestId('production-placed')).toBeVisible()
  await shoot('panel')
  await page.getByTestId('production-placed').getByRole('button').click()
  await expect.poll(() => Object.keys(calls.timeline.at(-1).overrides)).toEqual([])
  await settled(n)
  // A press again reaches the part; one more its words.
  await page.mouse.click(...middleOf('t-title'))
  await expect.poll(picked).toEqual(['t-title'])
  await expect(outline).toHaveCount(0)
  await page.waitForTimeout(500)
  await page.mouse.click(...middleOf('t-title'))
  await expect(page.getByTestId('production-words')).toBeFocused()
  // Picked on the strip after that, it is all of it on the picture again.
  await page.keyboard.press('Escape')
  await page.locator('[data-item="open"]').click()
  await page.locator('[data-item="t-title"]').click()
  await page.mouse.click(...middleOf('t-title'))
  await expect.poll(picked).toEqual(WHOLE)
  // Twice at once does both, from the start.
  await page.locator('[data-item="open"]').click()
  await page.mouse.click(...middleOf('t-subtitle'))
  await expect.poll(picked).toEqual(WHOLE)
  await page.waitForTimeout(500)
  await page.mouse.dblclick(...middleOf('t-subtitle'))
  await expect(page.getByTestId('production-words')).toBeFocused()
  await expect(page.getByTestId('production-words')).toHaveValue('Every Friday on Main Street')
  await page.keyboard.press('Escape')
  // Dragged without being picked first, all of it goes along.
  await page.locator('[data-item="open"]').click()
  before = boxes()
  n = calls.timeline.length
  await page.mouse.move(...middleOf('t-title'))
  await page.mouse.down()
  await page.mouse.move(middleOf('t-title')[0] + 40, middleOf('t-title')[1], { steps: 3 })
  await page.mouse.up()
  await settled(n)
  for (const id of WORDS) nearBox(box(id), { ...before[id], x: before[id].x + 40 * k }, id, 2)
  // Like any one thing, it is let go of when the playhead goes on to another shot.
  await expect.poll(picked).toEqual(WHOLE)
  await page.keyboard.press('ArrowDown')
  await expect.poll(picked).toEqual(['mix'])
})

test('a corner is held however small the outline gets, and one reset goes past what was saved', { timeout: 60000 }, async t => {
  // A version saved with the title moved and sized before.
  const was = { size: 1.6, position: [0.5, 0.4] }
  const { page, calls, item, grip, middleOf, outline, settled } = await bootGroup(t, { saved: { 't-title': was, 't-rule': was, 't-subtitle': was } })
  await page.locator('[data-item="t-title"]').click()
  await page.locator('[data-item="open"]').click()
  await page.mouse.click(...middleOf('t-title'))
  await expect(page.locator('[data-grip]')).toHaveCount(4)
  let n = calls.timeline.length
  const from = await outline.boundingBox()
  // Far below what words can be: they stop at the smallest, too thin for four corners when it is let go of.
  await drag(page, grip('top-right'), -from.width, from.height, async () => { await expect(grip('top-right')).toHaveCount(1) })
  await settled(n)
  assert.equal(calls.timeline.at(-1).overrides['t-title'].size, 0.4)
  assert.equal(item('t-rule').size, 0.4)
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await page.getByTestId('production-placed').getByRole('button').click()
  const sent = () => calls.timeline.at(-1).overrides
  await expect.poll(() => ['t-title', 't-rule', 't-subtitle'].map(id => [sent()[id].size, sent()[id].position])).toEqual([[null, null], [null, null], [null, null]])
  await expect(page.getByTestId('production-placed')).toHaveCount(0)
})

test('words, an arrow and a picture on top are picked with Shift, and stay as they are to each other', { timeout: 120000 }, async t => {
  const { page, calls, k, box, item, outline, grip, shoot, middleOf, picked, settled } = await bootGroup(t)
  await page.locator('[data-item="mix"]').click()
  await page.keyboard.press('Shift+ArrowRight')
  const MIX = ['note', 'pip', 'point']
  const shift = async id => { await page.keyboard.down('Shift'); await page.mouse.click(...(id === 'point' ? arrowSpot() : middleOf(id))); await page.keyboard.up('Shift') }
  const arrowSpot = () => middleOf('point')
  // The shot that was picked is let go of: it has no place on the picture.
  await shift('note')
  await expect.poll(picked).toEqual(['note'])
  await shift('pip')
  await shift('point')
  await expect.poll(picked).toEqual(MIX)
  await shift('pip')
  await expect.poll(picked).toEqual(['note', 'point'])
  await shift('pip')
  await expect(page.locator('[data-testid="production-group-each"]')).toHaveCount(3)
  await shoot('mixed')
  // Dragged by the picture.
  let before = Object.fromEntries(MIX.map(id => [id, box(id)]))
  let n = calls.timeline.length
  const [x, y] = middleOf('pip')
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x - 20, y + 15, { steps: 3 })
  await page.mouse.up()
  await settled(n)
  for (const id of MIX) nearBox(box(id), { ...before[id], x: before[id].x - 20 * k, y: before[id].y + 15 * k }, id, 2)
  // Sized by a corner, right after: the arrow's ends, its thickness and the picture with the words.
  before = Object.fromEntries(MIX.map(id => [id, box(id)]))
  const width = item('point').element.width
  const lines = b => Math.round(b.h / (item('note').font_size * 1.2))
  const rows = lines(before.note)
  assert.equal(rows, 2)
  n = calls.timeline.length
  const all = around(Object.values(before))
  await drag(page, grip('bottom-left'), 110, 0, () => shoot('mixed-held'))
  await settled(n)
  const g = (all.w - 110 * k) / all.w
  for (const id of MIX) nearGrown(box(id), grownFrom(before[id], [all.x + all.w, all.y], g), id)
  assert.ok(Math.abs(item('point').element.width - width * g) < 2e-4)
  assert.equal(lines(box('note')), rows)
  await shoot('mixed-made')
  assert.equal(calls.timeline.length, n + 1)
  // What the editor shows of it is the file's own frame.
  await page.locator('[data-item="mix"]').click()
  await expect(outline).toHaveCount(0)
  await sameAsFile(t, page, calls.timeline.at(-1), 'mixed')
})

/** What the player shows is the file's own frame, but for the edges of letters: far more is off the frame of the video as it was. */
async function sameAsFile(t, page, edits, what) {
  const frame = Math.round(await nowOf(page) * 24)
  const [made, was] = await Promise.all([exportedFrame(edits, frame), exportedFrame({ overrides: {}, takes: {}, params: {} }, frame)])
  const [off, before] = [await farOff(page, made), await farOff(page, was)]
  t.diagnostic(`${what}, frame ${frame}: ${off.toFixed(2)}% of it is off, ${before.toFixed(2)}% from what it was`)
  assert.ok(off < before / 2.5, `${off.toFixed(2)}% of the player's picture is not the file's, and ${before.toFixed(2)}% not what it was`)
}

/** The playhead, in seconds. */
async function nowOf(page) {
  const [m, s] = (await page.getByTestId('production-time').innerText()).split('/')[0].trim().split(':').map(Number)
  return m * 60 + s
}

test('what moves by keyframes, and what is not on screen, goes along with the rest', { timeout: 120000 }, async t => {
  const { page, calls, view, k, box, outline, grip, shoot, middleOf, picked, settled } = await bootGroup(t)
  await page.locator('[data-item="tilt"]').click()
  await page.keyboard.press('Shift+ArrowRight')
  for (const id of ['calm', 'cap1']) await page.locator(`[data-item="${id}"]`).click({ modifiers: ['Control'] })
  await expect.poll(picked).toEqual(['calm', 'cap1', 'tilt'])
  await shoot('keyframes')
  const seen = async () => { const b = await outline.boundingBox(); return { x: (b.x - view.x) * k, y: (b.y - view.y) * k, w: b.width * k, h: b.height * k } }
  // Moved: every one by the same amount, on screen or not.
  let before = Object.fromEntries(['tilt', 'calm', 'cap1'].map(id => [id, box(id)]))
  let was = await seen()
  let n = calls.timeline.length
  const [x, y] = middleOf('calm')
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x - 30, y - 12, { steps: 3 })
  await page.mouse.up()
  await settled(n)
  for (const id of ['tilt', 'calm', 'cap1']) nearBox(box(id), { ...before[id], x: before[id].x - 30 * k, y: before[id].y - 12 * k }, id, 2)
  nearBox(await seen(), { ...was, x: was.x - 30 * k, y: was.y - 12 * k }, 'the outline moved', 3)
  // Sized: what is seen now grows from the corner across, though one is turned and on its way.
  before = Object.fromEntries(['tilt', 'calm', 'cap1'].map(id => [id, box(id)]))
  was = await seen()
  n = calls.timeline.length
  let held = null
  await drag(page, grip('top-right'), -90, 0, async () => { held = await seen(); await shoot('keyframes-held') })
  await settled(n)
  const now = await seen()
  nearBox(now, held, 'the outline while it was held', 4)
  assert.ok(Math.abs(now.x - was.x) < 4 && Math.abs(now.y + now.h - was.y - was.h) < 4, JSON.stringify([was, now]))
  const g = (was.w - 90 * k) / was.w
  for (const id of ['tilt', 'calm', 'cap1']) assert.ok(Math.abs(box(id).w / before[id].w - g) < 0.03, `${id}'s size`)
  nearGrown(box('cap1'), grownFrom(before.cap1, [was.x, was.y + was.h], g), 'the caption off screen', 3)
  await shoot('keyframes-made')
  await page.locator('[data-item="turn"]').click()
  await sameAsFile(t, page, calls.timeline.at(-1), 'keyframes')
  // Two drags in a row, the second before the video is back with the first, both count.
  for (const id of ['tilt']) await page.locator(`[data-item="${id}"]`).click()
  await page.locator('[data-item="calm"]').click({ modifiers: ['Control'] })
  before = { calm: box('calm') }
  n = calls.timeline.length
  await drag(page, grip('top-right'), 40, 0)
  const o = await outline.boundingBox()
  const mid = [o.x + o.width / 2, o.y + 4]
  await page.mouse.move(...mid)
  await page.mouse.down()
  await page.mouse.move(mid[0] + 25, mid[1], { steps: 3 })
  await page.mouse.up()
  const kept = await outline.boundingBox()
  await settled(n + 1)
  const after = await outline.boundingBox()
  assert.ok(Math.abs(kept.x - after.x) < 3 && Math.abs(kept.width - after.width) < 4 && Math.abs(after.x - o.x - 25) < 3, JSON.stringify([o, kept, after]))
})

test('on a phone, a title is dragged and sized by touch as one', { timeout: 120000 }, async t => {
  const { page, calls, k, box, grip, outline, middleOf, settled } = await bootGroup(t, { width: 390, height: 700, phone: true })
  const cdp = await page.context().newCDPSession(page)
  const swipe = async ([x, y], dx, dy) => {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] })
    for (const f of [0.3, 0.6, 1]) await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: x + dx * f, y: y + dy * f }] })
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  }
  await page.locator('[data-item="t-title"]').tap()
  await page.locator('[data-item="open"]').tap()
  await page.touchscreen.tap(...middleOf('t-title'))
  await expect(outline).toBeVisible()
  const g = await grip('bottom-right').boundingBox()
  assert.ok(g.width > 43.9 && g.height > 43.9, JSON.stringify(g))
  await page.waitForTimeout(200)
  if (SHOTS) await page.screenshot({ path: join(SHOTS, 'group-phone.png') })
  let before = { title: box('t-title'), sub: box('t-subtitle') }
  let n = calls.timeline.length
  await swipe(middleOf('t-title'), 0, -20)
  await settled(n)
  nearBox(box('t-title'), { ...before.title, y: before.title.y - 20 * k }, 'the title', 4)
  nearBox(box('t-subtitle'), { ...before.sub, y: before.sub.y - 20 * k }, 'the subtitle', 4)
  before = { title: box('t-title'), sub: box('t-subtitle') }
  n = calls.timeline.length
  const b = await grip('bottom-right').boundingBox()
  await swipe([b.x + b.width / 2, b.y + b.height / 2], -40, 0)
  await settled(n)
  assert.ok(box('t-title').w < before.title.w * 0.95 && Math.abs(box('t-title').w / before.title.w - box('t-subtitle').w / before.sub.w) < 0.03)
})
