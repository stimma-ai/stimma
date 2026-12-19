// The video timeline in the chat's split view, against a fake server that
// builds timeline documents the way the real one does, over tiny real media.
import assert from 'node:assert/strict'
import test from 'node:test'
import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const hasFfmpeg = spawnSync('ffmpeg', ['-version']).status === 0
const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionStageTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

// ---- media: three colored clips with a tone, a still and a sound ----------------------

const COLORS = { 11: [230, 30, 30], 12: [30, 200, 60], 13: [40, 70, 230], 14: [240, 220, 40] }
function makeMedia() {
  const dir = mkdtempSync(join(tmpdir(), 'production-media-'))
  const hex = rgb => rgb.map(v => v.toString(16).padStart(2, '0')).join('')
  const run = args => {
    const r = spawnSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-y', ...args])
    if (r.status !== 0) throw new Error(String(r.stderr))
  }
  const files = {}
  for (const [id, freq] of [[11, 440], [12, 550], [13, 660]]) {
    const out = join(dir, `${id}.webm`)
    run(['-f', 'lavfi', '-i', `color=c=0x${hex(COLORS[id])}:s=320x180:d=3:r=24`, '-f', 'lavfi', '-i', `sine=frequency=${freq}:duration=3`,
      '-c:v', 'libvpx', '-b:v', '200k', '-g', '12', '-c:a', 'libopus', '-shortest', out])
    files[id] = { type: 'video/webm', body: readFileSync(out) }
  }
  run(['-f', 'lavfi', '-i', `color=c=0x${hex(COLORS[14])}:s=320x180:d=1`, '-frames:v', '1', join(dir, '14.png')])
  files[14] = { type: 'image/png', body: readFileSync(join(dir, '14.png')) }
  run(['-f', 'lavfi', '-i', 'sine=frequency=220:duration=10', '-c:a', 'pcm_s16le', join(dir, '15.wav')])
  files[15] = { type: 'audio/wav', body: readFileSync(join(dir, '15.wav')) }
  rmSync(dir, { recursive: true, force: true })
  return files
}

// ---- the fake server's program --------------------------------------------------------

const SLOTS = {
  arrive: { kind: 'clip', takes: [
    { id: 'a1', media_id: 11, media_hash: 'h11', label: 'Take 1', duration: 3, width: 320, height: 180, fps: 24, has_audio: true },
    { id: 'a2', media_id: 12, media_hash: 'h12', label: 'Take 2', duration: 3, width: 320, height: 180, fps: 24, has_audio: true },
  ] },
  stalls: { kind: 'clip', takes: [{ id: 's1', media_id: 13, media_hash: 'h13', label: 'Take 1', duration: 3, width: 320, height: 180, fps: 24, has_audio: true }] },
  lantern: { kind: 'still', takes: [{ id: 'l1', media_id: 14, media_hash: 'h14', label: 'Take 1', duration: null, width: 320, height: 180, fps: null, has_audio: false }] },
  music: { kind: 'audio', takes: [{ id: 'm1', media_id: 15, media_hash: 'h15', label: 'Take 1', duration: 10, has_audio: true }] },
}

function makeTimeline(edits) {
  const ov = id => edits.overrides?.[id] || {}
  const value = (name, dflt) => (edits.params && name in edits.params ? edits.params[name] : dflt)
  const pace = value('pace', 1)
  const music = value('music', true)
  const chosen = slot => edits.takes?.[slot] || SLOTS[slot].takes[0].id
  const take = slot => SLOTS[slot].takes.find(t => t.id === chosen(slot))
  const keys = o => Object.keys(o).filter(k => o[k] != null)
  const main = []
  let now = 0
  const card = { id: 'title-card', label: 'Title card', kind: 'card', track: 'V1', color: '#203040', line: 6, start: 0, duration: 1 * pace + (ov('title-card').dur_delta || 0), transition: { kind: 'cut', duration: 0 }, ov: ov('title-card'), edited: keys(ov('title-card')) }
  main.push(card); now = card.start + card.duration
  const shot = (id, slot, src, transition) => {
    const o = ov(id)
    const t = take(slot)
    const tr = o.transition || transition
    const srcIn = src[0] + (o.in_delta || 0)
    const srcOut = src[1] + (o.out_delta || 0)
    const overlap = tr.kind === 'dissolve' || tr.kind === 'wipe' ? tr.duration : 0
    const it = { id, label: id[0].toUpperCase() + id.slice(1), kind: 'clip', track: 'V1', slot, take: t.id, media_id: t.media_id, media_hash: t.media_hash,
      src_in: srcIn, src_out: srcOut, speed: 1, hold: false, crop: { x: 0, y: 0, w: 1, h: 1 }, box: { x: 0, y: 0, w: 320, h: 180 }, opacity: 1,
      media_duration: t.duration, has_audio: true, volume_db: o.volume_db ?? 0, mute: o.mute ?? false, transition: tr,
      start: now - overlap, duration: srcOut - srcIn, line: 9, ov: o, edited: keys(o), base: { in: src[0], out: src[1] } }
    if (tr.kind === 'dip' && main.length) main[main.length - 1].out = { kind: 'dip', duration: tr.duration, color: tr.color || '#000000' }
    main.push(it); now = it.start + it.duration
    return it
  }
  shot('arrive', 'arrive', [0, 3], { kind: 'cut', duration: 0 })
  const stalls = shot('stalls', 'stalls', [0.5, 3], { kind: 'dissolve', duration: 0.4 })
  const lo = ov('lantern')
  const ltr = lo.transition || { kind: 'dip', duration: 0.3, color: '#000000' }
  main[main.length - 1].out = ltr.kind === 'dip' ? { kind: 'dip', duration: ltr.duration, color: ltr.color || '#000000' } : undefined
  const lantern = { id: 'lantern', label: 'Lantern', kind: 'still', track: 'V1', slot: 'lantern', take: 'l1', media_id: 14, media_hash: 'h14', src_in: 0, src_out: 0, speed: 0, hold: false,
    crop: { x: 0, y: 0, w: 1, h: 1 }, box: { x: 0, y: 0, w: 320, h: 180 }, opacity: 1, media_duration: null, has_audio: false, transition: ltr,
    start: now, duration: 2 * pace + (lo.dur_delta || 0), line: 12, ov: lo, edited: keys(lo) }
  main.push(lantern); now = lantern.start + lantern.duration
  const pip = { id: 'pip', label: 'Corner', kind: 'still', track: 'V2', slot: 'lantern', take: 'l1', media_id: 14, media_hash: 'h14', src_in: 0, src_out: 0, speed: 0, hold: false,
    crop: { x: 0, y: 0, w: 1, h: 1 }, box: { x: 224, y: 12, w: 84, h: 47 }, opacity: 0.9, follows: 'stalls', start: stalls.start, duration: stalls.duration, line: 11, ov: {}, edited: [] }
  const text = [
    { id: 'title', label: 'Title', kind: 'text', track: 'text', text: ov('title').text ?? 'Night market', style: 'title', over: ['title-card'], start: 0, duration: card.duration,
      image: { key: 'title-key', width: 320, height: 180 }, line: 7, ov: ov('title'), edited: keys(ov('title')), base: { text: 'Night market' } },
  ]
  const audio = music ? [{ id: 'music', label: 'Music', kind: 'audio', track: 'audio', slot: 'music', take: 'm1', media_id: 15, media_hash: 'h15', src_in: 0, src_out: now,
    gain_db: ov('music').gain_db ?? -8, fade_in: 0.5, fade_out: 1, envelope: [], media_duration: 10, start: 0, duration: now, line: 15, ov: ov('music'), edited: keys(ov('music')) }] : []
  const slots = Object.fromEntries(Object.entries(SLOTS).map(([k, s]) => [k, { ...s, chosen: chosen(k) }]))
  return {
    width: 320, height: 180, fps: 24, background: '#000000', duration: now,
    params: [
      { name: 'pace', kind: 'number', label: 'Pace', default: 1, value: pace, min: 0.6, max: 1.6, step: 0.05, line: 3 },
      { name: 'music', kind: 'toggle', label: 'Music', default: true, value: music, line: 4 },
      { name: 'mood', kind: 'choice', label: 'Mood', default: 'warm', value: value('mood', 'warm'), options: [['warm', 'Warm'], ['cool', 'Cool']], line: 5 },
      { name: 'langs', kind: 'subset', label: 'Languages', default: ['en'], value: value('langs', ['en']), options: [{ value: 'en', label: 'English' }, { value: 'fr', label: 'French' }, { value: 'ja', label: 'Japanese' }], line: 5 },
    ],
    tracks: [
      { id: 'text', kind: 'text', items: text },
      { id: 'V2', kind: 'video', items: [pip] },
      { id: 'V1', kind: 'video', items: main },
      { id: 'audio', kind: 'audio', items: audio },
    ],
    slots,
    orphans: Object.keys(edits.overrides || {}).filter(id => !['title-card', 'arrive', 'stalls', 'lantern', 'title', 'music'].includes(id)).map(id => ({ id, keys: Object.keys(edits.overrides[id]) })),
  }
}

const icon = '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/></svg>'
const catalog = ['Favorite', 'Star'].map((name, i) => ({ id: i + 1, name, color: '#f43f5e', icon_svg: icon }))
let media = null

async function boot(t, { width = 1100, height = 700, enabled = true } = {}) {
  media ??= makeMedia()
  const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: Math.max(width + 40, 400), height: height + 40 }, colorScheme: 'dark' })
  page.setDefaultTimeout(8000)
  const calls = { timeline: [], draftPuts: [], draftDeletes: 0, revisions: [] }
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled } } })
    if (path === '/api/productions/media/100/timeline') {
      const edits = request.postDataJSON().edits
      calls.timeline.push(edits)
      if (edits.params?.pace === 9) return route.fulfill({ json: { ok: false, error: 'pace is too high', line: 3 } })
      return route.fulfill({ json: { ok: true, timeline: makeTimeline(edits) } })
    }
    if (path === '/api/productions/assets/1/draft') {
      if (method === 'PUT') calls.draftPuts.push(request.postDataJSON().edits)
      if (method === 'DELETE') calls.draftDeletes++
      return route.fulfill({ json: method === 'GET' ? { edits: { overrides: {}, takes: {}, params: {} } } : {} })
    }
    if (path === '/api/productions/media/100/revision') {
      calls.revisions.push(request.postDataJSON())
      return route.fulfill({ json: { asset_id: 1, revision_id: 2, media_id: 101, revision_number: 2 } })
    }
    if (path === '/api/productions/media/100/program') return route.fulfill({ json: { filename: 'video.py', source: '@production(width=320, height=180, fps=24)\ndef build(p):\n    ...\n' } })
    if (path.startsWith('/api/productions/text/')) {
      return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><text x="160" y="96" fill="white" font-size="22" text-anchor="middle" font-family="sans-serif">Night market</text></svg>' })
    }
    if (path.endsWith('/markers')) return route.fulfill({ json: catalog })
    if (path.endsWith('/markers/batch-get')) return route.fulfill({ json: {} })
    const file = path.match(/\/media\/(\d+)\/file$/)
    if (file && media[file[1]]) return route.fulfill({ contentType: media[file[1]].type, body: media[file[1]].body })
    const thumb = path.match(/\/media\/(\d+)\/thumbnail$/)
    if (thumb) {
      const rgb = COLORS[thumb[1]] || [90, 90, 90]
      return route.fulfill({ contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="rgb(${rgb})"/></svg>` })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('http://production-stage.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  const stage = page.getByTestId('production-stage')
  if (enabled) {
    await expect(stage).toBeVisible()
    await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  }
  return { page, calls, stage }
}

/** The color at a point of the picture, as the person sees it. */
async function colorAt(page, fx = 0.15, fy = 0.4) {
  const viewer = page.getByTestId('production-viewer')
  const shot = await viewer.screenshot()
  return page.evaluate(async ({ b64, fx, fy }) => {
    const bitmap = await createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height)
    const g = canvas.getContext('2d')
    g.drawImage(bitmap, 0, 0)
    return [...g.getImageData(Math.floor(bitmap.width * fx), Math.floor(bitmap.height * fy), 1, 1).data.slice(0, 3)]
  }, { b64: shot.toString('base64'), fx, fy })
}
const near = (rgb, want, tol = 60) => rgb.every((v, i) => Math.abs(v - want[i]) <= tol)
const timeNow = async page => {
  const text = await page.getByTestId('production-time').innerText()
  const [m, s] = text.split('/')[0].trim().split(':')
  return Number(m) * 60 + Number(s)
}
async function seekTo(page, t) {
  const ruler = page.getByTestId('production-ruler')
  const box = await ruler.boundingBox()
  const duration = await page.evaluate(() => Number(document.querySelector('[data-testid="production-transport"] [role="slider"]').getAttribute('aria-valuemax')))
  // The ruler maps time onto its width less 8px of padding each side.
  await ruler.click({ position: { x: 8 + (t / duration) * (box.width - 16), y: 8 } })
}

test('the timeline plays from its clips and seeks while paused', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page } = await boot(t)
  // Paused, a seek shows the right frame: the title card, then each clip.
  await seekTo(page, 0.5)
  await expect.poll(async () => near(await colorAt(page), [32, 48, 64], 14)).toBe(true)
  await seekTo(page, 2)
  await expect.poll(async () => near(await colorAt(page), COLORS[11])).toBe(true)
  await seekTo(page, 4.8)
  await expect.poll(async () => near(await colorAt(page), COLORS[13])).toBe(true)
  await seekTo(page, 7)
  await expect.poll(async () => near(await colorAt(page), COLORS[14])).toBe(true)

  // Playing: the clock advances and each clip shows in its turn.
  await seekTo(page, 0)
  await page.getByRole('button', { name: 'Play' }).click()
  await expect.poll(() => timeNow(page), { timeout: 8000 }).toBeGreaterThan(1.6)
  let rgb = await colorAt(page)
  assert.ok(near(rgb, COLORS[11]), `red clip at ~2 s, saw ${rgb}`)
  await expect.poll(() => timeNow(page), { timeout: 8000 }).toBeGreaterThan(4.3)
  rgb = await colorAt(page)
  assert.ok(near(rgb, COLORS[13]), `blue clip at ~4.5 s, saw ${rgb}`)
  // The clip's own sound plays from its element; the music through Web Audio.
  assert.equal(await page.evaluate(() => [...document.querySelectorAll('[data-testid="production-viewer"] video')].some(v => !v.paused && !v.muted)), true)
  await page.getByRole('button', { name: 'Pause' }).click()
  await expect(page.getByRole('button', { name: 'Play' })).toBeVisible()
  await page.waitForTimeout(100)
  const stopped = await timeNow(page)
  await page.waitForTimeout(400)
  assert.equal(await timeNow(page), stopped)
  assert.ok(stopped > 4.3 && stopped < 8, `stopped at ${stopped}`)
  // Space plays and pauses while the stage has focus; the arrows stay with the versions.
  await page.getByTestId('artifact-stage').focus()
  await page.keyboard.press('Space')
  await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible()
  await page.keyboard.press('Space')
  await expect(page.getByRole('button', { name: 'Play' })).toBeVisible()
})

test('with the switch off the same version plays as a plain video', { timeout: 30000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { enabled: false })
  await expect(page.getByTestId('artifact-stage').locator('video.object-contain')).toHaveCount(1)
  await expect(page.getByTestId('production-stage')).toHaveCount(0)
  assert.equal(calls.timeline.length, 0)
})

test('hand edits update the draft and ask for the timeline again', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  const requests = () => calls.timeline.length

  // Trim: drag the end of a clip; one request on release, then the draft is kept.
  await page.locator('[data-item="arrive"]').click()
  let before = requests()
  const end = page.locator('[data-item="arrive"] [data-edge="end"]')
  const eb = await end.boundingBox()
  await page.mouse.move(eb.x + eb.width / 2, eb.y + eb.height / 2)
  await page.mouse.down()
  await page.mouse.move(eb.x - 20, eb.y + eb.height / 2, { steps: 4 })
  await expect(page.locator('[data-item="arrive"]')).toContainText(/\d\.\d+ s/)
  assert.equal(requests(), before)
  await page.mouse.move(eb.x - 40, eb.y + eb.height / 2, { steps: 4 })
  await page.mouse.up()
  await expect.poll(requests).toBe(before + 1)
  const trimmed = calls.timeline.at(-1).overrides.arrive.out_delta
  assert.ok(trimmed < -0.1 && trimmed > -3, `trimmed ${trimmed}`)
  await expect.poll(() => calls.draftPuts.at(-1)?.overrides?.arrive?.out_delta).toBe(trimmed)
  await expect(page.getByTestId('production-changes')).toContainText('Trim')
  await expect(page.getByTestId('production-save')).toBeVisible()

  // Choosing a take: the green take now plays in that shot.
  before = requests()
  await page.locator('[data-take="a2"]').click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).takes.arrive, 'a2')
  await expect.poll(() => calls.draftPuts.at(-1)?.takes?.arrive).toBe('a2')
  await seekTo(page, 2)
  await expect.poll(async () => near(await colorAt(page), COLORS[12])).toBe(true)

  // Undo the trim from its chip.
  before = requests()
  await page.getByRole('button', { name: 'Undo trim' }).click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).overrides.arrive?.out_delta, undefined)

  // Knobs: a toggle and a number.
  const controls = page.getByTestId('production-controls')
  before = requests()
  await controls.locator('[data-param="music"] [role="switch"]').click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).params.music, false)
  await expect(page.locator('[data-row="audio"]')).toHaveCount(0)
  const pace = controls.locator('[data-param="pace"] [role="button"]')
  const pb = await pace.boundingBox()
  await page.mouse.move(pb.x + pb.width / 2, pb.y + pb.height / 2)
  await page.mouse.down()
  await page.mouse.move(pb.x + pb.width / 2 + 60, pb.y + pb.height / 2, { steps: 6 })
  await page.mouse.up()
  await expect.poll(() => calls.timeline.at(-1).params.pace > 1).toBe(true)
  await expect.poll(() => calls.draftPuts.at(-1)?.params?.pace > 1).toBe(true)

  // A program error keeps the last good timeline on screen.
  const good = await page.locator('[data-item]').count()
  await page.route('**/api/productions/media/100/timeline', route => route.fulfill({ json: { ok: false, error: 'pace is too high', line: 3 } }))
  await controls.locator('[data-param="mood"] [data-segment="1"]').click()
  await expect(page.getByTestId('production-error')).toContainText('pace is too high')
  assert.equal(await page.locator('[data-item]').count(), good)
  await page.unroute('**/api/productions/media/100/timeline')

  // Words of a text item.
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-words').fill('Night market, late')
  await expect.poll(() => calls.timeline.at(-1)?.overrides?.title?.text).toBe('Night market, late')
  await expect(page.getByTestId('production-error')).toHaveCount(0)

  // Save version: the edits go with it, and the stage moves to the new version.
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  const body = calls.revisions[0]
  assert.equal(body.chat_id, 1)
  assert.equal(body.edits.takes.arrive, 'a2')
  assert.equal(body.edits.overrides.title.text, 'Night market, late')
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  assert.deepEqual(await page.evaluate(() => window.stage.saved[0]), { asset_id: 1, revision_id: 2, media_id: 101, revision_number: 2 })
  await expect(page.getByTestId('production-save-row')).toHaveCount(0)
})

test('refer in chat puts the item, by its id, into the message', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page } = await boot(t)
  await page.locator('[data-item="stalls"]').click()
  await page.getByTestId('production-refer').click()
  const referred = await page.evaluate(() => window.stage.referred)
  assert.deepEqual(referred, [{ kind: 'shot', refKey: 'video-item:stalls', label: 'Stalls (0:04–0:06)', breadcrumb: 'Night market' }])
  await expect(page.getByTestId('chat-reference-tray')).toContainText('Stalls (0:04–0:06)')
  const message = await page.evaluate(() => window.stage.message())
  assert.equal(message, '> **Referring to:**\n> - Video item · **Stalls (0:04–0:06)** — in "Night market" `video-item:stalls`')
  // The join into a shot selects its transition.
  await page.locator('[data-join="stalls"]').click()
  await expect(page.getByTestId('production-transition')).toBeVisible()
  await expect(page.getByTestId('production-transition').locator('[aria-checked="true"]')).toHaveText('Dissolve')
})

for (const width of [320, 560, 1100]) {
  test(`at ${width}px nothing overflows sideways`, { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
    const { page, stage } = await boot(t, { width, height: width === 320 ? 640 : 700 })
    await page.locator('[data-item="stalls"]').click()
    await seekTo(page, 4.8)
    const report = await page.evaluate(() => {
      const root = document.querySelector('[data-testid="artifact-stage"]')
      const edge = root.getBoundingClientRect().right
      const strip = document.querySelector('[data-testid="production-timeline"] .overflow-x-auto')
      const over = [...root.querySelectorAll('*')].filter(el => {
        if (strip.contains(el) && el !== strip) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.right > edge + 1
      }).map(el => `${el.tagName.toLowerCase()}.${String(el.className).slice(0, 60)}`)
      return { over, scroll: root.scrollWidth - root.clientWidth, placement: document.querySelector('[data-testid="production-stage"]').dataset.placement }
    })
    assert.deepEqual(report.over, [])
    assert.equal(report.scroll, 0)
    assert.equal(report.placement, width >= 1100 ? 'beside' : 'below')
    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true })
      await page.locator('[data-testid="artifact-stage"]').screenshot({ path: join(SHOTS, `stage-${width}.png`) })
    }
    await expect(stage).toBeVisible()
  })
}
