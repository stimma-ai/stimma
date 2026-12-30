import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Captions put in by hand, laid out, drawn and exported by the real backend; and what the panel shows of the
// things only the agent makes.
const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const backend = fileURLToPath(new URL('../../backend', import.meta.url))
const scratch = mkdtempSync(join(tmpdir(), 'production-captions-'))
const talking = (w, h) => `@production(width=${w}, height=${h}, fps=24, background="#101014")
def build(p):
    p.card("night", dur=3.5, color="#1B1430")
    p.shot("maker", "talk", label="The maker")
    p.card("day", dur=3, color="#2E4A3A")
    p.audio("line", "line", at=0.5, label="Each cup takes four days")
    p.audio("other", "other", at=7.8, label="Then it goes in the kiln")
`
// Everything the panel no longer offers, used; and words that use none of it.
const USED = `@production(width=960, height=540, fps=24, background="#101014")
def build(p):
    a = p.card("a", dur=4, color="#26324A")
    p.text("plain", "Plain words", over=a, position=(0.3, 0.12))
    p.text("fading", "Fades", over=a, position=(0.75, 0.12), fade=0.5)
    p.text("long", "Long shadow", over=a, position=(0.3, 0.35), long_shadow=True)
    p.text("cut", "Cut out", over=a, position=(0.75, 0.35), box=True, knockout=True)
    k = p.text("kick", "Kicks", over=a, position=(0.3, 0.6))
    p.move(k, scale=p.pulse([0.5, 1.0, 1.5], of=k))
    o = p.text("once", "Once", over=a, position=(0.5, 0.6))
    p.move(o, scale=p.pulse([0.5], of=o))
    p.progress_bar("bar", over=a, value=0.5)
    p.lower_third("who", "Ana Reyes", "Potter", over=a, style={"emphasis": [{"words": "Ana", "fill": "#FFD84D"}]})
    p.icon("tick", "check", over=a, box=(0.7, 0.5, 0.1, 0.18))
    p.audio("music", "music", at=0)
`
const HELD = `@production(width=960, height=540, fps=24, background="#101014")
def build(p):
    a = p.shot("wide", "talk")
    p.layer("pip", "talk", over=a, box={"x": 560, "y": 70, "w": 240, "h": 135})
    p.text("title", "Night market", over=a, style="title")
    p.shape("box", "rect", box=(0.1, 0.65, 0.2, 0.2), over=a)
    p.arrow("point", (0.5, 0.8), (0.7, 0.7), over=a)
`
const python = `
import asyncio, json, os, subprocess, sys
from pathlib import Path
from productions.runner import run_program
from productions.render import render_timeline
from productions import bundle, frames, graphics, looks

HERE = Path(os.environ['HERE'])
async def main():
    frames.use_renderer(frames.Renderer(frames.Store(HERE / 'frames'), workers=2))
    names = HERE / 'names.png'
    graphics.font_names(names)
    print(json.dumps({"fonts": looks.font_catalog(), "looks": [{"id": k, "name": looks.LOOK_NAMES[k]} for k in looks.LOOKS],
                      "gradients": looks.GRADIENTS, "weights": {str(k): v for k, v in looks.WEIGHT_NAMES.items()}}), flush=True)
    for n, line in enumerate(sys.stdin):
        ask = json.loads(line)
        tl = await run_program(program_source=ask['program'], slots=ask['slots'], edits=bundle.merged_edits(None, ask['edits']))
        jobs = frames.plan_timeline(tl)
        frames.renderer().wait(list(dict.fromkeys(j.key for j in jobs)), 120)
        out = {}
        if ask.get('export'):
            video = HERE / f'out-{n}.mp4'
            await render_timeline(tl, media_paths={20: HERE / 'talk.mp4', 9: HERE / 'voice.wav', 10: HERE / 'voice.wav'}, out_path=video)
            for k in ask['export']:
                out[k] = str(HERE / f'out-{n}-{k}.png')
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(video), '-vf', f'select=eq(n\\\\,{k})', '-frames:v', '1', out[k]], check=True)
        print(json.dumps({'timeline': tl, 'exported': out}), flush=True)

asyncio.run(main())
`
const ffmpeg = (...args) => execFileSync('ffmpeg', ['-v', 'error', '-y', ...args])
ffmpeg('-f', 'lavfi', '-i', 'color=c=0x5A3A2A:s=320x180:r=24:d=4', '-f', 'lavfi', '-i', 'sine=frequency=300:duration=4', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', '-movflags', '+faststart', join(scratch, 'talk.mp4'))
ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=300:duration=2.5', join(scratch, 'voice.wav'))

const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
const server = spawn(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], { cwd: backend, stdio: ['pipe', 'pipe', 'inherit'], env: { ...process.env, HERE: scratch, STIMMA_CACHE_DIR: scratch } })
const answers = createInterface({ input: server.stdout })[Symbol.asyncIterator]()
const answer = async () => { const { value, done } = await answers.next(); if (done) throw new Error('the backend process ended'); return JSON.parse(value) }
let turn = answer()
const catalog = await turn
function made(ask) {
  const asked = turn.then(() => { server.stdin.write(`${JSON.stringify(ask)}\n`); return answer() })
  turn = asked.catch(() => {})
  return asked
}
test.after(async () => {
  const gone = new Promise(resolve => server.once('exit', resolve))
  server.stdin.end()
  await gone
  rmSync(scratch, { recursive: true, force: true })
})
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionCaptionsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

// [word, start, end] in the recording.
const SAID = {
  9: [['Each', 0.2, 0.45], ['cup', 0.5, 0.8], ['takes', 0.95, 1.2], ['four', 1.25, 1.5], ['days.', 1.6, 2.0]],
  10: [['Then', 0.2, 0.4], ['it', 0.45, 0.55], ['goes', 0.6, 0.85], ['in', 0.9, 1.0], ['the', 1.05, 1.15], ['kiln.', 1.2, 1.7]],
  20: [['I', 1.0, 1.1], ['like', 1.15, 1.4], ['the', 1.45, 1.55], ['slow', 1.6, 1.95], ['part.', 2.0, 2.4]],
}
const takeOf = (kind, media, duration, known) => ({ id: 't1', kind, media_id: media, media_hash: `h${media}`, label: 'Take 1', marks: {}, duration, has_audio: true,
  ...(kind === 'clip' ? { width: 320, height: 180, fps: 24 } : {}), ...(known.includes(media) ? { words: SAID[media] } : {}) })
const slotsFor = known => ({
  line: { kind: 'audio', takes: [takeOf('audio', 9, 2.5, known)] }, other: { kind: 'audio', takes: [takeOf('audio', 10, 2.5, known)] },
  talk: { kind: 'clip', takes: [takeOf('clip', 20, 4, known)] }, music: { kind: 'audio', takes: [takeOf('audio', 30, 30, known)] },
})

async function boot(t, { program = talking(1280, 720), width = 1180, height = 780, touch = false, known = [9, 10, 20], quiet = [30] } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: width + 40, height: height + 40 }, colorScheme: 'dark', ...(touch ? { hasTouch: true, isMobile: true } : {}) })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  // `known`: what somebody has listened to by now; the test adds to it.
  const calls = { timeline: [], doc: null, keys: [], known: [...known], quiet: [...quiet] }
  const ask = (edits, more = {}) => {
    const slots = slotsFor(calls.known)
    for (const s of Object.values(slots)) for (const take of s.takes) if (calls.quiet.includes(take.media_id)) take.quiet = true
    return made({ program, slots, edits, ...more })
  }
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<meta name="viewport" content="width=device-width, initial-scale=1"><div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    if (/\/productions\/media\/\d+\/timeline$/.test(path)) {
      const { edits } = request.postDataJSON()
      const { timeline } = await ask(edits)
      calls.timeline.push(edits)
      calls.doc = timeline
      calls.keys = timeline.tracks.find(tr => tr.id === 'text').items.flatMap(it => [...(it.frames.low || []), ...it.frames.full])
      return page.isClosed() ? undefined : route.fulfill({ json: { ok: true, timeline } })
    }
    if (path === '/api/productions/frames/status') {
      const { since } = request.postDataJSON()
      return route.fulfill({ json: { known: true, ready: calls.keys.slice(since), next: calls.keys.length, total: calls.keys.length, failed: [] } })
    }
    const frame = path.match(/\/productions\/frame\/([0-9a-f]{32})\.png$/)
    if (frame) return route.fulfill({ contentType: 'image/png', body: readFileSync(join(scratch, 'frames', frame[1].slice(0, 2), `${frame[1]}.png`)) })
    const said = path.match(/^\/api\/media\/(\d+)\/speech$/)
    if (said) {
      const id = Number(said[1])
      return route.fulfill({ json: calls.quiet.includes(id) ? { state: 'none', words: [] } : calls.known.includes(id) ? { state: 'words', words: SAID[id].map(w => [...w, 0.98, true]) } : { state: 'pending', words: [] } })
    }
    if (path.endsWith('/beats')) return route.fulfill({ json: { beats: [0.5, 1, 1.5, 2] } })
    if (path.endsWith('/peaks')) return route.fulfill({ contentType: 'application/octet-stream', body: Buffer.from(Array.from({ length: 240 }, (_, i) => (i > 60 && i < 145 ? 200 : 4))) })
    if (path === '/api/productions/fonts') return route.fulfill({ json: catalog })
    if (path === '/api/productions/fonts/names.png') return route.fulfill({ contentType: 'image/png', body: readFileSync(join(scratch, 'names.png')) })
    if (/\/media\/20\/file$/.test(path)) return route.fulfill({ contentType: 'video/mp4', body: readFileSync(join(scratch, 'talk.mp4')) })
    if (/\/media\/(9|10)\/file$/.test(path)) return route.fulfill({ contentType: 'audio/wav', body: readFileSync(join(scratch, 'voice.wav')) })
    if (/\/media\/\d+\/frames$/.test(path) || path.endsWith('/thumbnail')) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>' })
    if (path.endsWith('/markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: path.endsWith('/draft') ? { edits: { overrides: {}, takes: {}, params: {} } } : {} })
  })
  await page.goto('http://production-captions.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  await page.getByTestId('production-edit').click()
  await expect(page.locator('[data-item]').first()).toBeVisible()
  return { page, calls, ask }
}
const shoot = async (page, name) => { if (SHOTS) { mkdirSync(SHOTS, { recursive: true }); await page.waitForTimeout(250); await page.screenshot({ path: join(SHOTS, `${name}.png`) }) } }
const items = (calls, track = 'text') => calls.doc.tracks.find(tr => tr.id === track).items
const last = calls => calls.timeline.at(-1)
const captionsIn = calls => items(calls).filter(i => i.element?.type === 'captions')
const settled = page => expect(page.locator('[data-drawing]')).toHaveCount(0, { timeout: 15000 })
async function openTextMenu(page) {
  await page.getByTestId('production-add').click()
  await page.getByTestId('production-add-menu').getByRole('button', { name: 'Text' }).click()
  return page.locator('[data-add="captions"]')
}
/** Put the playhead on a frame of the video, by the ruler, then exactly with the arrow keys. */
async function goTo(page, calls, frame) {
  await page.getByTestId('production-ruler').focus()
  await page.keyboard.press('Home')
  for (let i = 0; i < Math.floor(frame / calls.doc.fps); i++) await page.keyboard.press('Shift+ArrowRight')
  for (let i = 0; i < frame % calls.doc.fps; i++) await page.keyboard.press('ArrowRight')
}
/** Mean brightness difference (0..255) between what the player shows and a picture. */
async function differenceFrom(page, png) {
  const shot = await page.getByTestId('production-viewer').screenshot()
  return page.evaluate(async ({ a, b }) => {
    const load = async b64 => createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
    const [p, q] = await Promise.all([a, b].map(load))
    const grab = img => { const g = new OffscreenCanvas(p.width, p.height).getContext('2d'); g.drawImage(img, 0, 0, p.width, p.height); return g.getImageData(0, 0, p.width, p.height).data }
    const [x, y] = [grab(p), grab(q)]
    let sum = 0
    for (let i = 0; i < x.length; i += 4) sum += Math.abs(0.299 * (x[i] - y[i]) + 0.587 * (x[i + 1] - y[i + 1]) + 0.114 * (x[i + 2] - y[i + 2]))
    return sum / (x.length / 4)
  }, { a: shot.toString('base64'), b: readFileSync(png).toString('base64') })
}

for (const [name, w, h, size] of [['wide', 1280, 720, {}], ['tall', 720, 1280, { width: 1000, height: 860 }]]) {
  test(`everything said gets captions, and the file has them as they are shown (${name})`, { timeout: 120000 }, async t => {
    const { page, calls, ask } = await boot(t, { program: talking(w, h), ...size })
    const tile = await openTextMenu(page)
    await expect(tile).toBeEnabled()
    await shoot(page, `captions-menu-${name}`)
    await tile.click()
    await expect.poll(() => captionsIn(calls).map(c => c.voice)).toEqual(['line', 'maker', 'other'])
    assert.deepEqual(Object.values(last(calls).added), ['maker', 'line', 'other'].map(voice => ({ kind: 'captions', voice })))
    // All of them are picked, to be changed together.
    await expect(page.locator('[data-item^="captions-"][aria-pressed="true"]')).toHaveCount(3)
    await settled(page)
    // "takes" (1.45 s), the last word of the line, a word in the shot, a quiet moment of it, and the last voice.
    const frames = [36, 52, 3.5 * 24 + 40, 3.5 * 24 + 10, Math.round(8.45 * 24)]
    const { exported } = await ask(last(calls), { export: frames })
    for (const frame of frames) {
      await goTo(page, calls, frame)
      await page.waitForTimeout(300)
      const d = await differenceFrom(page, exported[frame])
      await shoot(page, `captions-${name}-${frame}`)
      assert.ok(d < 3, `frame ${frame} differs from the file by ${d.toFixed(2)} on average`)
    }
    // Nothing is left to caption; one step takes them all back.
    await expect(await openTextMenu(page)).toBeDisabled()
    await expect(page.locator('[data-add="captions"]')).toHaveAttribute('title', 'Everything said has captions')
    await page.keyboard.press('Escape')
    await page.keyboard.press('Escape')
    await page.getByTestId('production-undo').click()
    await expect.poll(() => captionsIn(calls).length).toBe(0)
    assert.equal(last(calls).added, undefined)
    await expect(page.getByTestId('production-undo')).toBeDisabled()
  })
}

test('one line, or a shot, is captioned from its menu; its captions are changed like other words and stay with it', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="maker"]').click({ button: 'right' })
  await page.getByText('Caption this shot', { exact: true }).click()
  await expect.poll(() => captionsIn(calls).map(c => c.voice)).toEqual(['maker'])
  await page.locator('[data-item="line"]').click({ button: 'right' })
  await page.getByText('Caption this line', { exact: true }).click()
  await expect.poll(() => captionsIn(calls).map(c => c.voice)).toEqual(['line', 'maker'])
  await page.locator('[data-item="line"]').click({ button: 'right' })
  await expect(page.getByText('Split at the playhead')).toBeVisible()
  await expect(page.getByText(/^Caption th/)).toHaveCount(0)
  await page.keyboard.press('Escape')
  await shoot(page, 'panel-voice')

  // On the picture: moved, and pulled larger.
  const id = captionsIn(calls)[0].id
  const now = () => captionsIn(calls).find(c => c.id === id)
  await page.locator(`[data-item="${id}"]`).click()
  await settled(page)
  const outline = page.getByTestId('production-text-outline')
  await shoot(page, 'captions-panel')
  let b = await outline.boundingBox()
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2)
  await page.mouse.down()
  await page.mouse.move(b.x + b.width / 2, b.y - 120, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => now()?.element.at[1]).toBeLessThan(0.75)
  await page.locator('[data-grip="bottom-right"]').hover()
  const g = await page.locator('[data-grip="bottom-right"]').boundingBox()
  await page.mouse.down()
  await page.mouse.move(g.x + 60, g.y + 40, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => now()?.size).toBeGreaterThan(1.1)
  const panel = page.getByTestId('production-graphic')
  await panel.getByRole('radio', { name: 'Color' }).click()
  await panel.locator('[data-look="pill"]').click()
  await expect.poll(() => [now()?.element.mode, now()?.look]).toEqual(['color', 'pill'])
  // What the words of a graphic do not have is not offered.
  await expect(page.getByTestId('production-emphasis')).toHaveCount(0)
  await expect(panel.getByText('Align', { exact: true })).toHaveCount(0)
  // The other captions follow at a press.
  await page.getByTestId('production-match').click()
  const alike = () => captionsIn(calls).map(c => JSON.stringify([c.look, c.size, c.element.mode, c.element.at]))
  await expect.poll(() => new Set(alike()).size).toBe(1)
  await expect(page.getByTestId('production-match')).toHaveCount(0)

  // The voice later, and cut in two: they go along, and the rest of it has them too.
  const start = now().start
  await page.locator('[data-item="line"]').hover({ position: { x: 60, y: 8 } })
  await page.mouse.down()
  const at = await page.locator('[data-item="line"]').boundingBox()
  await page.mouse.move(at.x + 120, at.y + 8, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => now()?.start).toBeGreaterThan(start + 0.2)
  const voice = items(calls, 'audio').find(a => a.id === 'line')
  assert.ok(Math.abs(now().start + now().element.times[0] - voice.start - 0.2) < 0.03)
  await goTo(page, calls, Math.round((voice.start + 1.22) * 24))
  await page.locator('[data-item="line"]').click({ button: 'right' })
  await page.getByText('Split at the playhead').click()
  await expect.poll(() => captionsIn(calls).filter(c => c.voice.startsWith('line')).map(c => c.element.words.join(' '))).toEqual(['Each cup takes', 'four days.'])
  assert.equal(new Set(alike()).size, 1)
  await page.getByTestId('production-undo').click()
  await expect.poll(() => captionsIn(calls).filter(c => c.voice.startsWith('line')).length).toBe(1)
  // Held by themselves they stay where the voice is.
  const slid = calls.timeline.length
  await page.locator(`[data-item="${id}"]`).hover()
  await page.mouse.down()
  const c = await page.locator(`[data-item="${id}"]`).boundingBox()
  await page.mouse.move(c.x + c.width / 2 + 80, c.y + 6, { steps: 4 })
  await page.mouse.up()
  await page.waitForTimeout(150)
  assert.equal(calls.timeline.length, slid)
})

test('captions wait for words that are not known yet, and leave where nobody turns out to speak', { timeout: 60000 }, async t => {
  const { page, calls } = await boot(t, { known: [9] })
  await (await openTextMenu(page)).click()
  await expect.poll(() => captionsIn(calls).map(c => [c.voice, c.element.words.length])).toEqual([['line', 5], ['maker', 0], ['other', 0]])
  // Nothing to take hold of on the picture until then.
  await page.locator('[data-item^="captions-"]').nth(1).click()
  await expect(page.getByTestId('production-element')).toBeVisible()
  await expect(page.getByTestId('production-text-outline')).toHaveCount(0)
  await shoot(page, 'captions-waiting')
  calls.known.push(20)
  calls.quiet.push(10)
  await expect.poll(() => captionsIn(calls).map(c => [c.voice, c.element.words.length]), { timeout: 15000 }).toEqual([['line', 5], ['maker', 5]])
})

test('where nobody speaks there is nothing to caption, and the menu says so', { timeout: 60000 }, async t => {
  const { page } = await boot(t, { known: [], quiet: [9, 10, 20, 30] })
  const tile = await openTextMenu(page)
  await expect(tile).toBeDisabled()
  await expect(tile).toHaveAttribute('title', 'Nobody speaks in this video')
  await shoot(page, 'captions-nobody')
  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await page.locator('[data-item="maker"]').click({ button: 'right' })
  await expect(page.getByText('Separate its sound')).toBeVisible()
  await expect(page.getByText(/^Caption th/)).toHaveCount(0)
})

test('only the part of a clip that plays is captioned, and a picture on top once its sound is on', { timeout: 60000 }, async t => {
  // Its words are from 1.0 to 2.4 s; the shot plays what comes after.
  const { page, calls } = await boot(t, { program: `@production(width=960, height=540, fps=24, background="#101014")
def build(p):
    a = p.shot("quiet", "talk", src=(2.6, 4.0))
    b = p.card("day", dur=4, color="#2E4A3A")
    p.layer("pip", "talk", over=b, box={"x": 560, "y": 70, "w": 240, "h": 135})
` })
  const tile = await openTextMenu(page)
  await expect(tile).toBeDisabled()
  await expect(tile).toHaveAttribute('title', 'Nobody speaks in this video')
  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await page.locator('[data-item="pip"]').click()
  await page.getByTestId('production-tabs').getByRole('radio', { name: 'Sound' }).click()
  await page.getByRole('switch', { name: 'Mute' }).click()
  await (await openTextMenu(page)).click()
  await expect.poll(() => captionsIn(calls).map(c => [c.voice, c.element.words.length])).toEqual([['pip', 5]])
})

test('on a phone the captions are put in and picked by touch', { timeout: 60000 }, async t => {
  const { page, calls } = await boot(t, { width: 390, height: 740, touch: true })
  await page.getByTestId('production-add').tap()
  await page.getByTestId('production-add-menu').getByRole('button', { name: 'Text' }).tap()
  await shoot(page, 'phone-text-menu')
  await page.locator('[data-add="captions"]').tap()
  await expect.poll(() => captionsIn(calls).length).toBe(3)
  await settled(page)
  await page.locator('[data-item^="captions-"]').first().tap()
  await shoot(page, 'phone-captions')
  await page.getByTestId('production-panel-open').tap()
  await expect(page.getByTestId('production-element')).toHaveAttribute('data-type', 'captions')
  await shoot(page, 'phone-captions-panel')
})

// ---- what only the agent makes ---------------------------------------------------------------

test('the panel shows what an item uses, and only then', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { program: USED })
  await settled(page)
  const panel = page.getByTestId('production-panel')
  if (!await panel.isVisible()) await page.getByTestId('production-panel-open').click()
  const fade = panel.getByRole('slider', { name: 'Fade', exact: true })
  const long = panel.locator('[data-part="Long shadow"]')
  const cut = panel.getByText('Cut out letters')
  const beats = page.getByTestId('production-beats')
  const shown = async () => [await fade.count(), await long.count(), await cut.count(), await beats.count()]
  const undo = page.getByTestId('production-undo')
  const now = id => items(calls).find(i => i.id === id)

  await page.locator('[data-item="plain"]').click()
  await expect(panel.locator('[data-part="Box"]')).toBeVisible()
  assert.deepEqual(await shown(), [0, 0, 0, 0])
  await expect(page.getByTestId('production-keys')).toHaveCount(0)
  await shoot(page, 'panel-plain')
  // No box of plain words offers to cut its letters out either.
  await panel.locator('[data-part="Box"] [role="switch"]').first().click()
  await expect(panel.getByText('Each line')).toBeVisible()
  await expect(cut).toHaveCount(0)
  await undo.click()

  await page.locator('[data-item="fading"]').click()
  await expect(fade).toBeVisible()
  assert.deepEqual(await shown(), [1, 0, 0, 0])
  assert.equal(now('fading').fade_in, 0.5)
  await fade.focus()
  await page.keyboard.press('Home')
  await expect.poll(() => now('fading').fade_in).toBe(0)
  await expect(fade).toBeVisible()
  await undo.click()
  await expect.poll(() => now('fading').fade_in).toBe(0.5)

  await page.locator('[data-item="long"]').click()
  await expect(long).toBeVisible()
  assert.deepEqual(await shown(), [0, 1, 0, 0])
  await long.scrollIntoViewIfNeeded()
  await shoot(page, 'panel-long-shadow')
  await long.getByRole('switch').click()
  await expect.poll(() => now('long').look_style.long_shadow).toBe(null)
  // Off, it can be turned on again for as long as the words are selected.
  await expect(long).toBeVisible()
  await page.locator('[data-item="plain"]').click()
  await expect(long).toHaveCount(0)
  await page.locator('[data-item="long"]').click()
  await expect(panel.locator('[data-part="Glow"]')).toBeVisible()
  await expect(long).toHaveCount(0)
  await undo.click()
  await expect.poll(() => !!now('long').look_style.long_shadow).toBe(true)
  await expect(long).toBeVisible()

  await page.locator('[data-item="cut"]').click()
  await expect(cut).toBeVisible()
  assert.deepEqual(await shown(), [0, 0, 1, 0])
  await panel.getByRole('switch', { name: 'Letters cut out of the box' }).click()
  await expect.poll(() => now('cut').look_style.knockout).toBe(false)
  await undo.click()
  await expect.poll(() => now('cut').look_style.knockout).toBe(true)

  await page.locator('[data-item="kick"]').click()
  await expect(beats).toHaveText('Stop kicking on the beats')
  assert.deepEqual(await shown(), [0, 0, 0, 1])
  await beats.scrollIntoViewIfNeeded()
  await shoot(page, 'panel-kicks')
  await beats.click()
  await expect.poll(() => now('kick').motion?.keys?.scale).toBe(undefined)
  await expect(beats).toHaveCount(0)
  await undo.click()
  await expect.poll(() => now('kick').motion?.keys?.scale?.length).toBe(6)
  await expect(beats).toBeVisible()
  await page.locator('[data-item="once"]').click()
  await expect(beats).toBeVisible()

  // The keyframes are listed with their view, and not without.
  await page.getByTestId('production-keyframes').click()
  await expect(page.getByTestId('production-keys')).toBeVisible()
  await page.getByTestId('production-keyframes').click()
  await expect(page.getByTestId('production-keys')).toHaveCount(0)

  // A name with a word set apart keeps the way to change that.
  await page.locator('[data-item="who"]').click()
  await expect(page.getByTestId('production-emphasis').getByRole('textbox', { name: 'Words that stand out' })).toHaveValue('Ana')

  // A progress bar and an icon are changed, moved and sized like before.
  await page.locator('[data-item="bar"]').click()
  await panel.getByRole('slider', { name: 'Filled' }).focus()
  await page.keyboard.press('Home')
  await expect.poll(() => now('bar').element.value).toBe(0)
  await page.locator('[data-item="tick"]').click()
  await panel.getByRole('button', { name: 'star' }).click()
  await expect.poll(() => now('tick').element.name).toBe('star')
  await settled(page)
  const width = now('tick').element.box[2]
  const g = await page.locator('[data-grip="bottom-right"]').boundingBox()
  await page.mouse.move(g.x + g.width / 2, g.y + g.height / 2)
  await page.mouse.down()
  await page.mouse.move(g.x + 40, g.y + 40, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => now('tick').element.box[2]).toBeGreaterThan(width * 1.1)
  await shoot(page, 'panel-icon')
  // The sounds and the whole video keep their fades.
  await page.locator('[data-item="music"]').click()
  await expect(panel.getByRole('slider', { name: 'Fade in' })).toBeVisible()
  await expect(panel.getByRole('slider', { name: 'Fade out' })).toBeVisible()
  await shoot(page, 'panel-sound')
})

// ---- the keyboard -----------------------------------------------------------------------------

test('Escape puts back what is dragged or pulled on the picture', { timeout: 120000 }, async t => {
  const { page, calls } = await boot(t, { program: HELD })
  await settled(page)
  const box = async sel => { const b = await page.locator(sel).first().boundingBox(); return { x: b.x + b.width / 2, y: b.y + b.height / 2, w: b.width } }
  /** Hold what is at `from`, take it along, and press Escape before it is let go of. */
  async function escaped(from, seen) {
    const before = await seen()
    const asked = calls.timeline.length
    await page.mouse.move(from.x, from.y)
    await page.mouse.down()
    await page.mouse.move(from.x + 50, from.y + 34, { steps: 4 })
    await expect.poll(seen).not.toEqual(before)
    await page.keyboard.press('Escape')
    await expect.poll(seen).toEqual(before)
    await page.mouse.move(from.x + 90, from.y + 60, { steps: 3 })
    await page.mouse.up()
    await page.waitForTimeout(120)
    assert.deepEqual(await seen(), before)
    assert.equal(calls.timeline.length, asked, 'nothing was changed')
    await expect(page.getByTestId('production-undo')).toBeDisabled()
    await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'edit')
  }
  const edges = sel => async () => { const b = await page.locator(sel).first().boundingBox(); return Object.values(b).map(Math.round) }
  const picked = id => expect(page.locator(`[data-item="${id}"]`)).toHaveAttribute('aria-pressed', 'true')
  const outline = '[data-testid="production-text-outline"]'
  for (const id of ['title', 'box']) {
    await page.locator(`[data-item="${id}"]`).click()
    await escaped(await box(outline), edges(outline))
    await picked(id)
    await escaped(await box('[data-grip="bottom-right"]'), edges(outline))
    await picked(id)
  }
  await page.locator('[data-item="point"]').click()
  await escaped(await box('[data-grip="end"]'), edges('[data-grip="end"]'))
  await picked('point')
  await page.locator('[data-item="pip"]').click()
  const layer = '[data-testid="production-layer-outline"]'
  await escaped(await box(layer), edges(layer))
  await escaped(await box('[data-corner="bottom-right"]'), edges(layer))
  await picked('pip')
  // The picture inside its frame.
  await page.locator('[data-item="wide"]').click()
  const zoom = page.getByTestId('production-panel').getByRole('slider', { name: 'Zoom' })
  await page.getByTestId('production-tabs').getByRole('radio', { name: 'Picture' }).click()
  await zoom.focus()
  for (let i = 0; i < 10; i++) await page.keyboard.press('ArrowRight')
  await expect.poll(() => last(calls).overrides.wide?.frame?.zoom).toBeGreaterThan(1.3)
  const view = await page.getByTestId('production-viewer').boundingBox()
  const asked = calls.timeline.length
  await page.mouse.move(view.x + 40, view.y + 40)
  await page.mouse.down()
  await page.mouse.move(view.x + 90, view.y + 80, { steps: 4 })
  await page.keyboard.press('Escape')
  await page.mouse.up()
  await page.waitForTimeout(120)
  assert.equal(calls.timeline.length, asked)
  // Let go of without it, it does move.
  await page.mouse.move(view.x + 40, view.y + 40)
  await page.mouse.down()
  await page.mouse.move(view.x + 90, view.y + 80, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => last(calls).overrides.wide?.frame?.x).toBeTruthy()
})

test('the handle for which part of a clip plays moves by the arrow keys', { timeout: 60000 }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="maker"]').click()
  // Shorter, so that there is another part to play.
  const length = page.getByTestId('production-timing')
  await expect(length).toBeVisible()
  await page.keyboard.press('ArrowRight')
  for (let i = 0; i < 2; i++) await page.keyboard.press('Shift+ArrowRight')
  await page.keyboard.press('w')
  const shotNow = () => items(calls, 'V1').find(i => i.id === 'maker')
  await expect.poll(() => shotNow().src_out).toBeLessThan(3)
  const handle = page.getByTestId('production-window-part')
  const clock = () => page.getByTestId('production-ruler').getAttribute('aria-valuenow')
  await handle.focus()
  const at = await clock()
  const from = shotNow().src_in
  for (const [key, frames] of [['ArrowRight', 1], ['Shift+ArrowRight', 11], ['ArrowUp', 12], ['ArrowLeft', 11], ['ArrowDown', 10]]) {
    await page.keyboard.press(key)
    await expect.poll(() => Math.round((shotNow().src_in - from) * 24), { message: key }).toBe(frames)
  }
  await page.keyboard.press('End')
  await expect.poll(() => shotNow().src_out).toBeCloseTo(4, 1)
  await page.keyboard.press('Home')
  await expect.poll(() => shotNow().src_in).toBe(0)
  assert.equal(await clock(), at)
  await expect(handle).toBeFocused()
  // Elsewhere the arrows are the playhead's again.
  await page.getByTestId('production-ruler').focus()
  await page.keyboard.press('Shift+ArrowRight')
  await expect.poll(clock).not.toBe(at)
})
