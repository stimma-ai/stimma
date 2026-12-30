// The video timeline in the chat's split view, against a fake server that
// builds timeline documents the way the real one does, over tiny real media.
import assert from 'node:assert/strict'
import test from 'node:test'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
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
// Builds timeline documents the way the server does: frame-quantized lengths,
// rippled trims, transitions shortened to fit, a dip split over the join,
// removal, a hand order, held last frames and framing.

const FPS = 24
// What a drawn frame shows, by its key: [words, size, position, frame width, frame height].
const FRAMES = new Map()
function frameKey(spec) {
  const key = createHash('md5').update(JSON.stringify(spec)).digest('hex')
  FRAMES.set(key, spec)
  return key
}
const FONTS = [{ family: 'Inter', role: 'sans', role_name: 'Sans', weights: [100, 900], italic: true },
  { family: 'Bangers', role: 'display', role_name: 'Display', weights: [400, 400], italic: false }]
const PLAIN = { font: 'Inter', weight: 700, italic: false, caps: false, tracking: 0, line_height: 1.2, wrap: 0.88, fill: '#FFFFFF',
  stroke: null, shadow: { color: 'auto', opacity: 0.55, blur: 0.08, x: 0, y: 0.04 }, box: null, glow: null, long_shadow: null, knockout: false, emphasis: [] }
// The frame: landscape unless a test asks for a portrait video.
let W = 320
let H = 180
/** Words that overlap in time, each on a row of its own. */
let LAYERS = 0
const SLOTS = {
  arrive: { kind: 'clip', takes: [
    { id: 'a1', media_id: 11, media_hash: 'h11', label: 'Take 1', duration: 3, width: 320, height: 180, fps: 24, has_audio: true },
    { id: 'a2', media_id: 12, media_hash: 'h12', label: 'Take 2', duration: 3, width: 320, height: 180, fps: 24, has_audio: true },
  ] },
  stalls: { kind: 'clip', takes: [{ id: 's1', media_id: 13, media_hash: 'h13', label: 'Take 1', duration: 3, width: 320, height: 180, fps: 24, has_audio: true }] },
  lantern: { kind: 'still', takes: [{ id: 'l1', media_id: 14, media_hash: 'h14', label: 'Take 1', duration: null, width: 320, height: 180, fps: null, has_audio: false }] },
  music: { kind: 'audio', takes: [{ id: 'm1', media_id: 15, media_hash: 'h15', label: 'Take 1', duration: 10, has_audio: true }] },
}
const IDS = ['title-card', 'arrive', 'stalls', 'lantern', 'pip', 'title', 'caption', 'music']
const snap = v => Math.round(v * FPS) / FPS
const r6 = v => Math.round(v * 1e6) / 1e6
const clampN = (v, lo, hi) => Math.min(hi, Math.max(lo, v))

/** Saved edits with a draft over them: a null takes a key back to the program's. */
function mergeEdits(saved, draft) {
  const out = { overrides: {}, takes: { ...(saved.takes || {}) }, params: { ...(saved.params || {}) } }
  for (const [id, ov] of Object.entries(saved.overrides || {})) out.overrides[id] = { ...ov }
  for (const [id, ov] of Object.entries(draft?.overrides || {})) {
    const merged = { ...(out.overrides[id] || {}) }
    for (const [k, v] of Object.entries(ov)) { if (v === null) delete merged[k]; else merged[k] = v }
    if (Object.keys(merged).length) out.overrides[id] = merged
    else delete out.overrides[id]
  }
  for (const [k, v] of Object.entries(draft?.takes || {})) { if (v === null) delete out.takes[k]; else out.takes[k] = v }
  for (const [k, v] of Object.entries(draft?.params || {})) { if (v === null) delete out.params[k]; else out.params[k] = v }
  const order = draft && 'order' in draft ? draft.order : saved.order
  if (Array.isArray(order)) out.order = order
  return out
}

function makeTimeline(edits) {
  const ov = id => edits.overrides?.[id] || {}
  const value = (name, dflt) => (edits.params && name in edits.params ? edits.params[name] : dflt)
  const pace = value('pace', 1)
  const music = value('music', true)
  const chosen = slot => edits.takes?.[slot] || SLOTS[slot].takes[0].id
  const take = slot => SLOTS[slot].takes.find(t => t.id === chosen(slot))
  const keys = o => Object.keys(o).filter(k => o[k] != null)
  const warnings = []
  const picture = (it, o) => {
    const f = { mode: o.frame?.mode ?? 'fill', zoom: o.frame?.zoom ?? 1, x: o.frame?.x ?? 0, y: o.frame?.y ?? 0 }
    const area = { x: 0, y: 0, w: W, h: H }
    const bw = W * f.zoom
    const bh = H * f.zoom
    const box = { x: area.x + (area.w - bw) * (f.x + 1) / 2, y: area.y + (area.h - bh) * (f.y + 1) / 2, w: bw, h: bh }
    if (o.adjust) it = { ...it, adjust: o.adjust }
    if (o.move && o.move.kind !== 'none') it = { ...it, move: o.move }
    return { ...it, frame: f, area, box, crop: { x: 0, y: 0, w: 1, h: 1 }, media_width: 320, media_height: 180 }
  }
  const program = [
    { id: 'title-card', label: 'Title card', kind: 'card', color: '#203040', line: 6, dur: 1 * pace, tr: { kind: 'cut', duration: 0 } },
    { id: 'arrive', slot: 'arrive', kind: 'clip', src: [0, 3], line: 9, tr: { kind: 'cut', duration: 0 } },
    { id: 'stalls', slot: 'stalls', kind: 'clip', src: [0.5, 3], line: 10, tr: { kind: 'dissolve', duration: 0.4 } },
    { id: 'lantern', slot: 'lantern', kind: 'still', line: 12, dur: 2 * pace, tr: { kind: 'dip', duration: 0.3, color: '#000000' } },
  ]
  const resolved = {}
  for (const d of program) {
    const o = ov(d.id)
    const base = { transition: d.tr, ...(d.kind === 'clip' ? { volume_db: 0, mute: false } : {}) }
    let it
    if (d.kind === 'card') {
      it = { id: d.id, label: d.label, kind: 'card', color: d.color, duration: snap(d.dur + (o.dur_delta || 0)) }
    } else if (d.kind === 'still') {
      it = picture({ id: d.id, label: 'Lantern', kind: 'still', slot: d.slot, take: 'l1', media_id: 14, media_hash: 'h14', src_in: 0, src_out: 0, speed: 0, hold: true,
        opacity: 1, media_duration: null, has_audio: false, freeze: 0, duration: snap(d.dur + (o.dur_delta || 0)) }, o)
    } else {
      const t = take(d.slot)
      const mine = !o.trim_take || o.trim_take === t.id
      const frame = 1 / t.fps
      const srcIn = clampN(d.src[0] + (mine ? o.in_delta || 0 : 0), 0, t.duration - frame)
      const srcOut = clampN(d.src[1] + (mine ? o.out_delta || 0 : 0), srcIn + frame, t.duration)
      const speed = o.speed ?? 1
      const freeze = mine ? clampN(o.freeze || 0, 0, 10) : 0
      it = picture({ id: d.id, label: d.id[0].toUpperCase() + d.id.slice(1), kind: 'clip', slot: d.slot, take: t.id, media_id: t.media_id, media_hash: t.media_hash,
        src_in: r6(srcIn), src_out: r6(srcOut), speed, hold: false, opacity: 1, media_duration: t.duration, has_audio: true,
        volume_db: o.volume_db ?? 0, mute: o.mute ?? false, freeze: r6(freeze), duration: snap((srcOut - srcIn) / speed + freeze) }, o)
    }
    Object.assign(it, { track: 'V1', line: d.line, ov: o, edited: keys(o), base, asked: o.transition || d.tr })
    resolved[d.id] = it
  }
  // Removed by hand, and the order by hand.
  const removed = program.filter(d => ov(d.id).hidden === true)
  const visible = program.filter(d => ov(d.id).hidden !== true).map(d => d.id)
  let order = (edits.order || []).filter(id => visible.includes(id))
  for (const id of visible) {
    if (order.includes(id)) continue
    const before = program.map(d => d.id).slice(0, program.findIndex(d => d.id === id)).reverse().find(p => order.includes(p))
    order.splice(before ? order.indexOf(before) + 1 : 0, 0, id)
  }
  // Lay out the main track.
  const main = []
  let now = 0
  for (const id of order) {
    const it = resolved[id]
    const prev = main[main.length - 1]
    let tr = prev ? { ...it.asked } : { kind: 'cut', duration: 0 }
    if (tr.kind !== 'cut') {
      const asked = tr.duration
      const spare = prev.transition.kind === 'dissolve' || prev.transition.kind === 'wipe' ? prev.duration - prev.transition.duration : prev.duration
      let limit = 0.8 * spare
      if (tr.kind !== 'dip') limit = Math.min(limit, 0.8 * it.duration)
      const want = Math.round(asked * FPS)
      const room = Math.floor(limit * FPS + 1e-6)
      const d = Math.min(want, room) / FPS
      if (room < want) warnings.push(`the ${tr.kind} into '${id}' was shortened from ${asked}s to ${r6(d)}s to fit the shots around it`)
      tr = d > 0 ? { ...tr, duration: r6(d), ...(room < want ? { asked } : {}) } : { kind: 'cut', duration: 0 }
    }
    it.transition = tr
    it.out = null
    it.start = r6(tr.kind === 'dissolve' || tr.kind === 'wipe' ? now - tr.duration : now)
    if (prev && tr.kind === 'dip') prev.out = { kind: 'dip', duration: r6(tr.duration / 2), color: tr.color || '#000000' }
    delete it.asked
    main.push(it)
    now = it.start + it.duration
  }
  const at = Object.fromEntries(main.map(m => [m.id, m]))
  const overlay = []
  if (at.stalls) overlay.push(picture({ id: 'pip', label: 'Corner', kind: 'still', track: 'V2', slot: 'lantern', take: 'l1', media_id: 14, media_hash: 'h14', src_in: 0, src_out: 0, speed: 0, hold: true,
    opacity: 0.9, follows: 'stalls', over: ['stalls'], start: at.stalls.start, duration: at.stalls.duration, line: 11, ov: {}, edited: [], freeze: 0 }, {}))
  // Overlays keep their own box: a small picture in the corner.
  if (overlay[0]) {
    const o = ov('pip')
    const w = o.place ? o.place.w * W : 84
    const h = o.place ? w * 47 / 84 : 47
    const rect = o.place ? { x: o.place.x * W - w / 2, y: o.place.y * H - h / 2, w, h } : { x: 224, y: 12, w, h }
    const from = o.from_delta || 0
    Object.assign(overlay[0], { area: rect, box: rect, picture: rect, ov: o, opacity: o.opacity ?? 0.9, start: overlay[0].start + from, duration: overlay[0].duration - from + (o.to_delta || 0) })
  }
  const fadeOf = (item, o) => {
    if (o.fade != null) return [o.fade, o.fade]
    const tr = item?.transition
    const fin = tr && (tr.kind === 'dissolve' || tr.kind === 'wipe') ? tr.duration : tr?.kind === 'dip' ? tr.duration / 2 : 0
    return [r6(fin), r6(item?.out?.kind === 'dip' ? item.out.duration : 0)]
  }
  const textItem = (id, words, over, line) => {
    const o = ov(id)
    const host = at[over]
    if (!host) return null
    const text = o.text ?? words
    const size = o.size ?? 1
    const position = o.position ?? [0.5, 0.53]
    const px = 22 * size
    const bw = text.length * px * 0.55
    const bh = px * 1.25
    const [fin, fout] = fadeOf(host, o)
    // Drawn by doodla on the server: here one frame the size of the picture, its words set by the fake frame route.
    const key = frameKey([text, px, position, W, H])
    return { id, label: id === 'title' ? 'Title' : 'Caption', kind: 'text', track: 'text', text, style: 'title', over: [over], start: host.start, duration: host.duration,
      fade_in: fin, fade_out: fout, size, position, draw: 'doodla', look: 'plain', look_style: PLAIN,
      frames: { rect: { x: 0, y: 0, w: W, h: H }, full: [key], low: null, at: [0], low_scale: null, moves: false },
      image: { key: null, width: W, height: H, bbox: { x: position[0] * W - bw / 2, y: position[1] * H - bh / 2, w: bw, h: bh } },
      line, ov: o, edited: keys(o), base: { text: words } }
  }
  const text = [textItem('title', 'Night market', 'title-card', 7), textItem('caption', 'Every stall', 'stalls', 8)].filter(Boolean)
  for (let i = 0; i < LAYERS; i++) text.push({ ...textItem('title', `Layer ${i + 1}`, 'title-card', 7), id: `layer-${i + 1}`, label: `Layer ${i + 1}`, start: 0, duration: 7 })
  const mo = ov('music')
  const audio = music ? [{ id: 'music', label: 'Music', kind: 'audio', track: 'audio', slot: 'music', take: 'm1', media_id: 15, media_hash: 'h15', src_in: 0, src_out: r6(now),
    gain_db: mo.gain_db ?? -8, fade_in: mo.fade_in ?? 0.5, fade_out: mo.fade_out ?? 1, envelope: [], media_duration: 10, start: 0, duration: r6(now), line: 15, ov: mo, edited: keys(mo), base: { gain_db: -8, fade_in: 0.5, fade_out: 1 } }] : []
  const slots = Object.fromEntries(Object.entries(SLOTS).map(([k, s]) => [k, { ...s, chosen: chosen(k) }]))
  const programOrder = program.map(d => d.id)
  return {
    width: W, height: H, fps: FPS, background: '#000000', duration: r6(now), end_fade: value('@end_fade', 0), frames_token: 'stage',
    params: [
      { name: 'pace', kind: 'number', label: 'Pace', default: 1, value: pace, min: 0.6, max: 1.6, step: 0.05, line: 3 },
      { name: 'music', kind: 'toggle', label: 'Music', default: true, value: music, line: 4 },
      { name: 'mood', kind: 'choice', label: 'Mood', default: 'warm', value: value('mood', 'warm'), options: [['warm', 'Warm'], ['cool', 'Cool']], line: 5 },
      { name: 'langs', kind: 'subset', label: 'Languages', default: ['en'], value: value('langs', ['en']), options: [{ value: 'en', label: 'English' }, { value: 'fr', label: 'French' }, { value: 'ja', label: 'Japanese' }], line: 5 },
    ],
    tracks: [
      { id: 'text', kind: 'text', items: text },
      { id: 'V2', kind: 'video', items: overlay },
      { id: 'V1', kind: 'video', items: main },
      { id: 'audio', kind: 'audio', items: audio },
    ],
    slots,
    removed: removed.map(d => ({ id: d.id, label: resolved[d.id].label, kind: d.kind === 'card' ? 'card' : 'shot', media_id: resolved[d.id].media_id ?? null, line: d.line })),
    order: { program: programOrder, hand: order.join() !== programOrder.filter(id => visible.includes(id)).join() },
    warnings,
    orphans: Object.keys(edits.overrides || {}).filter(id => !IDS.includes(id)).map(id => ({ id, keys: Object.keys(edits.overrides[id]) })),
  }
}

const icon = '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/></svg>'
const catalog = ['Favorite', 'Star'].map((name, i) => ({ id: i + 1, name, color: '#f43f5e', icon_svg: icon }))
let media = null

async function boot(t, { width = 1100, height = 700, enabled = true, portrait = false, edit = true, panel = true, saved = null, touch = false, draft = null, unread = false, strips = null, layers = 0 } = {}) {
  media ??= makeMedia()
  LAYERS = layers
  ;[W, H] = portrait ? [180, 320] : [320, 180]
  const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: Math.max(width + 40, 400), height: height + 40 }, colorScheme: 'dark', hasTouch: touch })
  page.setDefaultTimeout(8000)
  const calls = { timeline: [], delay: 0, offline: false, unread, assetDrafts: {}, draftPuts: [], draftDeletes: 0, revisions: [], strips: [], thumbs: [] }
  // What each version has saved, as the server keeps it.
  const versions = { 100: saved || { overrides: {}, takes: {}, params: {} } }
  let stored = draft
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    if (calls.offline) return route.abort('internetdisconnected')
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled } } })
    const live = path.match(/^\/api\/productions\/media\/(\d+)\/timeline$/)
    if (live && versions[live[1]]) {
      const edits = request.postDataJSON().edits
      calls.timeline.push(edits)
      if (calls.delay) await new Promise(resolve => setTimeout(resolve, calls.delay))
      if (edits.params?.pace === 9) return route.fulfill({ json: { ok: false, error: 'pace is too high', line: 3 } })
      return route.fulfill({ json: { ok: true, timeline: makeTimeline(mergeEdits(versions[live[1]], edits)) } })
    }
    const frames = path.match(/^\/api\/productions\/media\/(\d+)\/frames$/)
    if (frames) {
      calls.unready = calls.unready || ![11, 13].every(id => calls.thumbs.includes(id))
      calls.strips.push(`${frames[1]}x${url.searchParams.get('count')}`)
      if (await strips?.(Number(frames[1])) === 'failed') return route.fulfill({ status: 422, json: { detail: 'Unable to read frames from this clip.' } })
      const count = Number(url.searchParams.get('count')) || 8
      const fh = Number(url.searchParams.get('height')) || 48
      const fw = Math.round(fh * 16 / 9)
      const rgb = COLORS[frames[1]] || [90, 90, 90]
      const rects = Array.from({ length: count }, (_, i) => {
        const k = 0.45 + 0.55 * (i / Math.max(1, count - 1))
        return `<rect x="${i * fw}" width="${fw}" height="${fh}" fill="rgb(${rgb.map(v => Math.round(v * k))})"/><rect x="${i * fw + fw / 2 - 1}" y="${fh * 0.3}" width="2" height="${fh * 0.4}" fill="white" opacity="0.5"/>`
      }).join('')
      return route.fulfill({ contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="${fw * count}" height="${fh}">${rects}</svg>` })
    }
    const kept = path.match(/^\/api\/productions\/assets\/(\d+)\/draft$/)
    if (kept && method === 'PUT') calls.assetDrafts[kept[1]] = request.postDataJSON().edits
    if (kept && method === 'GET' && calls.unread) return route.fulfill({ status: 503, json: {} })
    if (kept) {
      if (method === 'PUT') { calls.draftPuts.push(request.postDataJSON().edits); stored = request.postDataJSON().edits }
      if (method === 'DELETE') { calls.draftDeletes++; stored = null }
      return route.fulfill({ json: method === 'GET' ? { edits: stored || { overrides: {}, takes: {}, params: {} } } : { token: method === 'PUT' ? `writing ${calls.draftPuts.length}` : null } })
    }
    const rev = path.match(/^\/api\/productions\/media\/(\d+)\/revision$/)
    if (rev) {
      const body = request.postDataJSON()
      calls.revisions.push(body)
      calls.saves = [...(calls.saves || []), Number(rev[1])]
      const n = calls.revisions.length + 1
      versions[100 + n - 1] = mergeEdits(versions[rev[1]], body.edits)
      stored = null
      await calls.rendering
      return route.fulfill({ json: { asset_id: body.as_new_asset ? 2 : 1, revision_id: n, media_id: 100 + n - 1, revision_number: n } })
    }
    if (/^\/api\/productions\/media\/\d+\/program$/.test(path)) return route.fulfill({ json: { filename: 'video.py', source: '@production(width=320, height=180, fps=24)\ndef build(p):\n    ...\n' } })
    if (path === '/api/productions/frames/status') {
      const { since = 0 } = request.postDataJSON()
      const all = [...FRAMES.keys()]
      return route.fulfill({ json: { known: true, ready: all.slice(since), next: all.length, total: all.length, failed: [] } })
    }
    const drawn = path.match(/^\/api\/productions\/frame\/([0-9a-f]{32})\.png$/)
    if (drawn && FRAMES.has(drawn[1])) {
      const [words, px, [cx, cy], fw, fh] = FRAMES.get(drawn[1])
      const esc = String(words).replace(/[<&>]/g, c => ({ '<': '&lt;', '&': '&amp;', '>': '&gt;' }[c]))
      return route.fulfill({ contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="${fw}" height="${fh}"><text x="${cx * fw}" y="${cy * fh + px * 0.35}" fill="white" font-size="${px}" text-anchor="middle" font-family="sans-serif">${esc}</text></svg>` })
    }
    if (path === '/api/productions/fonts') return route.fulfill({ json: { fonts: FONTS, looks: [], gradients: {}, weights: {} } })
    if (path.endsWith('/markers')) return route.fulfill({ json: catalog })
    if (path.endsWith('/markers/batch-get')) return route.fulfill({ json: {} })
    const file = path.match(/\/media\/(\d+)\/file$/)
    if (file && media[file[1]]) return route.fulfill({ contentType: media[file[1]].type, body: media[file[1]].body })
    const thumb = path.match(/\/media\/(\d+)\/thumbnail$/)
    if (thumb) {
      calls.thumbs.push(Number(thumb[1]))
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
    if (edit) {
      await page.getByTestId('production-edit').click()
      await expect(page.locator('[data-item="arrive"]')).toBeVisible()
      if (panel && await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
    }
  }
  return { page, calls, stage, versions }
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
/** A tab of the open panel: part, look, sound or video. */
const openTab = (page, name) => page.getByTestId('production-tabs').locator(`[data-segment="${name}"]`).click()
const near = (rgb, want, tol = 60) => rgb.every((v, i) => Math.abs(v - want[i]) <= tol)
const timeNow = async page => {
  const text = await page.getByTestId('production-time').innerText()
  const [m, s] = text.split('/')[0].trim().split(':')
  return Number(m) * 60 + Number(s)
}
/** Where an element is once it has stopped moving: a panel opening or an edit's new timeline
    shifts what is under it, and a click at the old place misses on a busy machine. */
async function steadyBox(locator) {
  let last = null
  let since = Date.now()
  await expect.poll(async () => {
    const box = await locator.boundingBox()
    if (!box || JSON.stringify(box) !== JSON.stringify(last)) { last = box; since = Date.now(); return false }
    return Date.now() - since >= 150
  }, { intervals: [30] }).toBe(true)
  return last
}

async function seekTo(page, t) {
  const ruler = page.getByTestId('production-ruler')
  const box = await steadyBox(ruler)
  const duration = await page.evaluate(() => Number(document.querySelector('[data-testid="production-ruler"]').getAttribute('aria-valuemax')))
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
  await page.getByRole('button', { name: 'Play', exact: true }).click()
  await expect.poll(() => timeNow(page), { timeout: 8000 }).toBeGreaterThan(1.6)
  let rgb = await colorAt(page)
  assert.ok(near(rgb, COLORS[11]), `red clip at ~2 s, saw ${rgb}`)
  await expect.poll(() => timeNow(page), { timeout: 8000 }).toBeGreaterThan(4.3)
  rgb = await colorAt(page)
  assert.ok(near(rgb, COLORS[13]), `blue clip at ~4.5 s, saw ${rgb}`)
  // The clip's own sound plays from its element; the music through Web Audio.
  assert.equal(await page.evaluate(() => [...document.querySelectorAll('[data-testid="production-viewer"] video')].some(v => !v.paused && !v.muted)), true)
  await page.getByRole('button', { name: 'Pause' }).click()
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeVisible()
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
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeVisible()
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
  const end = page.locator('[data-edge-of="arrive"][data-edge="end"]')
  const eb = await end.boundingBox()
  await page.mouse.move(eb.x + eb.width / 2, eb.y + eb.height / 2)
  await page.mouse.down()
  await page.mouse.move(eb.x - 20, eb.y + eb.height / 2, { steps: 4 })
  await expect(page.getByTestId('production-readout')).toContainText(/\d\.\d+ s/)
  assert.equal(requests(), before)
  await page.mouse.move(eb.x - 40, eb.y + eb.height / 2, { steps: 4 })
  await page.mouse.up()
  await expect.poll(requests).toBe(before + 1)
  const trimmed = calls.timeline.at(-1).overrides.arrive.out_delta
  assert.ok(trimmed < -0.1 && trimmed > -3, `trimmed ${trimmed}`)
  await expect.poll(() => calls.draftPuts.at(-1)?.overrides?.arrive?.out_delta).toBe(trimmed)
  await expect(page.getByTestId('production-save')).toBeVisible()

  // The length goes back to the program's from its row; the take it was made on goes with it.
  before = requests()
  await page.getByRole('button', { name: 'Back to the original length' }).click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).overrides.arrive?.out_delta, undefined)
  assert.equal(calls.timeline.at(-1).overrides.arrive?.trim_take, undefined)

  // Choosing a take: the green take now plays in that shot, and the playhead stays where it was.
  await seekTo(page, 2)
  const watching = await timeNow(page)
  before = requests()
  await page.locator('[data-take="a2"]').click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).takes.arrive, 'a2')
  await expect.poll(() => calls.draftPuts.at(-1)?.takes?.arrive).toBe('a2')
  await expect.poll(async () => near(await colorAt(page), COLORS[12])).toBe(true)
  assert.equal(await timeNow(page), watching)

  // Knobs: a toggle and a number.
  await openTab(page, 'video')
  const controls = page.getByTestId('production-controls')
  before = requests()
  await controls.locator('[data-param="music"] [role="switch"]').click()
  await expect.poll(requests).toBe(before + 1)
  assert.equal(calls.timeline.at(-1).params.music, false)
  await expect(page.locator('[data-row="audio"]')).toHaveCount(0)
  const pace = controls.locator('[data-param="pace"] [role="button"]')
  const pb = await steadyBox(pace)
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

test('it opens as a player; Edit brings the strip, with the properties in one line', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { edit: false, width: 760 })
  await expect(page.getByTestId('production-timeline')).toHaveCount(0)
  await expect(page.getByTestId('production-scrubber')).toBeVisible()
  // Watching, no key changes the video.
  await page.getByTestId('production-viewer').hover()
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('Delete')
  await page.waitForTimeout(200)
  assert.equal(calls.timeline.length, 1)
  await page.getByTestId('production-edit').click()
  await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  await expect(page.getByTestId('production-scrubber')).toHaveCount(0)
  // The strip fills its width from the start.
  const fill = await page.getByTestId('production-strip').evaluate(el => el.querySelector('[data-item="lantern"]').getBoundingClientRect().right / el.getBoundingClientRect().right)
  assert.ok(fill > 0.97, `filled ${fill}`)

  // The bar: takes, and values that open their own group.
  await page.locator('[data-item="arrive"]').click()
  await page.getByTestId('production-bar').locator('[data-take="a2"]').click()
  await expect.poll(() => lastEdits(calls).takes.arrive).toBe('a2')
  const pop = page.getByTestId('production-pop')
  await page.locator('[data-join="stalls"]').click()
  await expect(pop).toContainText('Transition from Arrive')
  await pop.locator('[data-segment="wipe"]').click()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.transition?.kind).toBe('wipe')
  await expect(pop).toBeVisible()
  await page.locator('[data-item="arrive"]').click()
  await expect(pop).toHaveCount(0)

  // The panel stays open from shot to shot, and is there again next time.
  await page.getByTestId('production-panel-open').click()
  await expect(page.getByTestId('production-panel')).toBeVisible()
  await expect(page.getByTestId('production-bar')).toHaveCount(0)
  await page.locator('[data-item="lantern"]').click()
  await expect(page.getByTestId('production-selected-name')).toHaveText('Lantern')
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-panel')).toHaveCount(0)
  await page.getByTestId('production-edit').click()
  await expect(page.getByTestId('production-panel')).toBeVisible()
  await page.getByTestId('production-panel-close').click()
  // Escape never throws you out of the editor; Done is the way back to watching.
  await page.getByTestId('production-ruler').hover()
  await page.keyboard.press('Escape')
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'edit')
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-timeline')).toHaveCount(0)
  await expect(page.getByTestId('production-edit')).toBeVisible()
})

test('the panel is about the shot on screen, and its block is plainly marked', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  const name = page.getByTestId('production-selected-name')
  const marked = page.locator('[data-item][aria-pressed="true"]')
  // It opens on the shot under the playhead; moving the playhead brings the panel along.
  await expect(name).toHaveText('Title card')
  await seekTo(page, 2)
  await expect(name).toHaveText('Arrive')
  await expect(page.locator('[data-take]')).toHaveCount(2)
  await seekTo(page, 4.8)
  await expect(name).toHaveText('Stalls')
  await expect(marked).toHaveAttribute('data-item', 'stalls')
  // Never the takes of a shot that is not on screen.
  await expect(page.locator('[data-take]')).toHaveCount(0)

  // The mark is drawn over the frames, not under them: the block's edge is the selection's color.
  await seekTo(page, 2)
  await expect(page.locator('[data-item="arrive"] [data-selected]')).toBeVisible()
  const edge = await page.locator('[data-item="arrive"]').evaluate(el => {
    const r = el.getBoundingClientRect()
    const mark = el.querySelector('[data-selected]')
    return { last: el.lastElementChild === mark, width: getComputedStyle(mark).borderTopWidth, covers: mark.getBoundingClientRect().width / r.width }
  })
  assert.deepEqual(edge, { last: true, width: '2px', covers: 1 })
  const strip = await page.locator('[data-item="arrive"]').screenshot()
  const [r, g, b] = await page.evaluate(async b64 => {
    const bitmap = await createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
    const c = new OffscreenCanvas(bitmap.width, bitmap.height).getContext('2d')
    c.drawImage(bitmap, 0, 0)
    return [...c.getImageData(Math.floor(bitmap.width / 2), bitmap.height - 1, 1, 1).data]
  }, strip.toString('base64'))
  assert.ok(b > 200 && b > r + 60 && b > g + 60, `bottom edge ${[r, g, b]} over red frames`)

  // While playing it holds still; stopped, it is the shot that was reached.
  await seekTo(page, 3.2)
  await page.getByRole('button', { name: 'Play', exact: true }).click()
  await expect.poll(() => timeNow(page), { timeout: 8000 }).toBeGreaterThan(4.3)
  await expect(name).toHaveText('Arrive')
  await page.getByRole('button', { name: 'Pause' }).click()
  await expect(name).toHaveText('Stalls')
  assert.equal(calls.draftPuts.length, 0)
})

test('while playing, a picked take plays from its start', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  const pause = page.getByRole('button', { name: 'Pause' })
  await seekTo(page, 2)
  await page.getByRole('button', { name: 'Play', exact: true }).click()
  await expect.poll(() => timeNow(page)).toBeGreaterThan(2.4)
  await page.locator('[data-take="a2"]').click()
  await expect.poll(() => lastEdits(calls).takes.arrive).toBe('a2')
  // Back to the shot's start at 1 s, and on from there, in the new take.
  await expect.poll(() => timeNow(page), { intervals: [30] }).toBeLessThan(1.8)
  assert.ok(await timeNow(page) >= ARRIVE_START)
  await expect(pause).toBeVisible()
  await expect.poll(() => timeNow(page)).toBeGreaterThan(1.9)
  assert.ok(near(await colorAt(page), COLORS[12]))
  // The take that is already playing starts over too, and nothing is edited.
  const n = calls.timeline.length
  await page.locator('[data-take="a2"]').click()
  await expect.poll(() => timeNow(page), { intervals: [30] }).toBeLessThan(1.6)
  await expect(pause).toBeVisible()
  assert.equal(calls.timeline.length, n)
})

for (const latency of [0, 700]) {
  test(`a slider in the panel edits, and undo works right after it, with ${latency} ms to the server`, { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
    const { page, calls } = await boot(t)
    const db = () => lastEdits(calls).overrides.arrive?.volume_db ?? null
    await page.locator('[data-item="arrive"]').click()
    await openTab(page, 'sound')
    const volume = page.getByTestId('production-sound').locator('input[type="range"]')
    await volume.scrollIntoViewIfNeeded()
    const vb = await steadyBox(volume)
    calls.delay = latency
    await page.mouse.click(vb.x + vb.width * 0.25, vb.y + vb.height / 2)
    await expect.poll(db).toBeLessThan(-20)
    const at = await timeNow(page)
    const clicked = db()
    // The arrows go on from there, however long the video takes to be laid out again.
    await page.keyboard.press('ArrowRight')
    await page.keyboard.press('ArrowRight')
    await expect.poll(db).toBe(clicked + 1)
    assert.equal(await timeNow(page), at)
    await page.getByRole('button', { name: 'Back to the original volume' }).click()
    await expect.poll(db).toBe(null)
    await volume.focus()
    await page.keyboard.press('Control+z')
    await expect.poll(db).toBe(clicked + 1)
    // Taken back, the next step is from what it is again.
    await page.keyboard.press('Control+z')
    await page.keyboard.press('ArrowRight')
    await expect.poll(db).toBe(0.5)
  })
}

for (const [stored, key, next] of [[-20, 'ArrowRight', 0.5], [-0.5, 'ArrowLeft', -0.5]]) {
  test(`a volume of ${stored} dB stored earlier is let go of at once`, { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
    const { page, calls } = await boot(t, { draft: { overrides: { arrive: { volume_db: stored } }, takes: {}, params: {} } })
    await page.locator('[data-item="arrive"]').click()
    await openTab(page, 'sound')
    const volume = page.getByTestId('production-sound').getByRole('slider', { name: 'Volume' })
    await expect(volume).toHaveAttribute('aria-valuetext', `−${-stored} dB`)
    calls.delay = 700
    await page.getByRole('button', { name: 'Back to the original volume' }).click()
    await expect.poll(() => lastEdits(calls).overrides.arrive?.volume_db ?? null, { intervals: [20] }).toBe(null)
    await volume.focus()
    await page.keyboard.press(key)
    await expect.poll(() => lastEdits(calls).overrides.arrive?.volume_db).toBe(next)
  })
}

test('steps in the panel add up while the server is still at the first', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  const panel = page.getByTestId('production-panel')
  const press = async (name, times, key = 'ArrowRight') => {
    const slider = panel.getByRole('slider', { name, exact: true })
    await slider.focus()
    for (let i = 0; i < times; i++) await page.keyboard.press(key)
    return slider
  }
  const of = id => lastEdits(calls).overrides[id] || {}
  calls.delay = 700
  await page.locator('[data-item="arrive"]').click()
  const speed = await press('Speed', 3)
  await expect(speed).toHaveAttribute('aria-valuetext', '1.15×')
  await expect.poll(() => of('arrive').speed).toBe(1.15)
  await openTab(page, 'look')
  await press('Saturation', 4)
  await expect.poll(() => of('arrive').adjust?.saturation).toBe(0.04)
  await press('Zoom', 3)
  await expect.poll(() => of('arrive').frame?.zoom).toBe(1.15)
  // Dragged out and back to where it was, all before an answer: it is where it was.
  await openTab(page, 'sound')
  const volume = panel.getByRole('slider', { name: 'Volume' })
  await press('Volume', 2, 'ArrowLeft')
  await expect.poll(() => of('arrive').volume_db, { intervals: [20] }).toBe(-1)
  await press('Volume', 2)
  await expect.poll(() => of('arrive').volume_db).toBe(0)
  await expect(volume).toHaveAttribute('aria-valuetext', /^0/)

  // A sound's fade, and the whole video's own controls.
  await page.locator('[data-item="music"]').click()
  await press('Fade in', 3)
  await expect.poll(() => of('music').fade_in).toBe(0.65)
  await openTab(page, 'video')
  await press('Pace', 3)
  await expect.poll(() => lastEdits(calls).params.pace).toBe(1.15)
  await press('Fade out at end', 3)
  await expect.poll(() => lastEdits(calls).params['@end_fade']).toBe(0.3)
})

for (const width of [296, 320, 560, 1100]) {
  test(`at ${width}px nothing overflows sideways`, { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
    const { page, stage } = await boot(t, { width, height: width <= 320 ? 640 : 700, panel: width >= 1100 })
    await page.locator('[data-item="stalls"]').click()
    await seekTo(page, 4.8)
    const report = await page.evaluate(() => {
      const root = document.querySelector('[data-testid="artifact-stage"]')
      const edge = root.getBoundingClientRect().right
      const strip = document.querySelector('[data-testid="production-strip"]')
      const over = [...root.querySelectorAll('*')].filter(el => {
        if (strip.contains(el) && el !== strip) return false
        const r = el.getBoundingClientRect()
        return r.width > 0 && r.right > edge + 1
      }).map(el => `${el.tagName.toLowerCase()}.${String(el.className).slice(0, 60)}`)
      return { over, scroll: root.scrollWidth - root.clientWidth, placement: document.querySelector('[data-testid="production-stage"]').dataset.panel }
    })
    assert.deepEqual(report.over, [])
    assert.equal(report.scroll, 0)
    assert.equal(report.placement, width >= 1100 ? 'beside' : 'closed')
    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true })
      await page.locator('[data-testid="artifact-stage"]').screenshot({ path: join(SHOTS, `stage-${width}.png`) })
    }
    await expect(stage).toBeVisible()
    // Another shot starts at the top of the panel, with its name in view.
    if (width < 1100) return
    const panel = page.getByTestId('production-panel')
    await panel.evaluate(el => { el.scrollTop = 200 })
    await page.locator('[data-item="arrive"]').click()
    await expect.poll(() => panel.evaluate(el => el.scrollTop)).toBe(0)
  })
}

// ---- the frames along the shots ----------------------------------------------------------

/** How a shot's picture is drawn: its thumbnails and its frames, and whether they are one grid. */
const stripLook = (page, id) => page.locator(`[data-item="${id}"]`).evaluate(block => {
  const thumbs = block.querySelector('[data-thumbs]')
  const frames = block.querySelector('[data-frames]')
  const css = getComputedStyle(thumbs)
  const [w, h] = css.backgroundSize.split(' ').map(parseFloat)
  const at = thumbs.getBoundingClientRect()
  const tile = frames?.firstElementChild.getBoundingClientRect()
  return {
    dimmed: css.opacity < 1, repeats: css.backgroundRepeat, picture: css.backgroundImage.includes('/thumbnail'), w, h, high: at.height, wide: at.width,
    frames: !!frames, shown: frames ? Number(getComputedStyle(frames).opacity) : 0,
    tile: tile ? [tile.left - at.left, tile.top - at.top, tile.width, tile.height] : null,
  }
})
/** From now on, note every shot that goes back to a loading strip or loses its frames, and every fade of frames. */
const watchStrips = page => page.evaluate(() => {
  window.lost = []
  window.fades = 0
  document.addEventListener('transitionrun', e => { if (e.target.hasAttribute?.('data-frames')) window.fades++ })
  const look = () => {
    for (const block of document.querySelectorAll('[data-row="main"] [data-item]')) {
      const thumbs = block.querySelector('[data-thumbs]')
      if (thumbs?.classList.contains('opacity-70')) window.lost.push(`${block.dataset.item} loading`)
      if (['arrive', 'stalls'].includes(block.dataset.item) && !block.querySelector('[data-frames]')) window.lost.push(`${block.dataset.item} without frames`)
    }
  }
  new MutationObserver(look).observe(document.body, { subtree: true, childList: true, attributes: true })
})

test('a shot looks like a strip from the first moment, and its frames fade in on the same grid', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  let arrived
  const held = new Promise(resolve => { arrived = resolve })
  const { page, calls } = await boot(t, { strips: () => held })
  // The thumbnail at a frame's true size and shape, again and again, dimmed; nothing moves.
  await expect.poll(() => calls.strips.length).toBe(2)
  assert.equal(calls.unready, false, 'the thumbnails of every clip are asked for before any strip')
  const before = await stripLook(page, 'arrive')
  assert.deepEqual({ dimmed: before.dimmed, repeats: before.repeats, picture: before.picture, frames: before.frames }, { dimmed: true, repeats: 'repeat-x', picture: true, frames: false })
  assert.equal(before.h, before.high)
  assert.ok(Math.abs(before.w / before.h - 16 / 9) < 0.02 && before.wide > before.w * 2, JSON.stringify(before))
  assert.equal(await page.locator('[data-item="arrive"]').evaluate(el => el.getAnimations({ subtree: true }).length), 0)
  // A still has the same look, and is all there.
  const still = await stripLook(page, 'lantern')
  assert.deepEqual({ dimmed: still.dimmed, repeats: still.repeats, w: still.w, h: still.h }, { dimmed: false, repeats: 'repeat-x', w: before.w, h: before.h })
  await shot(page, 'strips-loading')

  await page.evaluate(() => {
    window.fades = 0
    document.addEventListener('transitionrun', e => { if (e.target.hasAttribute?.('data-frames') && e.propertyName === 'opacity') window.fades++ })
  })
  await page.waitForTimeout(120)
  arrived()
  await expect.poll(async () => (await stripLook(page, 'arrive')).shown).toBe(1)
  const after = await stripLook(page, 'arrive')
  assert.deepEqual(after.tile, [0, 0, before.w, before.h])
  assert.equal(await page.evaluate(() => window.fades), 2)
  await shot(page, 'strips-loaded')

  // Another take of a shot has its frames to fetch; from then on neither is ever seen loading again.
  await page.locator('[data-item="arrive"]').click()
  await page.locator('[data-take="a2"]').click()
  await expect.poll(() => calls.strips.includes('12x12')).toBe(true)
  await expect.poll(async () => (await stripLook(page, 'arrive')).shown).toBe(1)
  await watchStrips(page)
  await page.locator('[data-take="a1"]').click()
  await expect.poll(() => lastEdits(calls).takes.arrive ?? 'a1').toBe('a1')
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -40)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta < -0.1).toBe(true)
  const wide = (await box(page, 'arrive')).width
  await page.getByTestId('production-ruler').hover()
  await page.keyboard.down('Control')
  await page.mouse.wheel(0, -300)
  await page.keyboard.up('Control')
  await expect.poll(async () => (await box(page, 'arrive')).width).toBeGreaterThan(wide * 1.2)
  // The editor built again, as when a version is saved.
  await page.evaluate(() => window.stage.remount())
  await expect(page.locator('[data-item="arrive"] [data-frames]')).toBeVisible()
  assert.deepEqual(await page.evaluate(() => [window.lost, window.fades]), [[], 0])
})

test('a strip that cannot be made leaves the thumbnail, in full light', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { strips: async id => (id === 11 ? 'failed' : null) })
  await expect(page.locator('[data-item="stalls"] [data-frames]')).toBeVisible()
  await expect.poll(async () => (await stripLook(page, 'arrive')).dimmed).toBe(false)
  const look = await stripLook(page, 'arrive')
  assert.deepEqual([look.frames, look.picture, look.repeats], [false, true, 'repeat-x'])
  // An edit does not ask for it again, or dim it.
  await page.locator('[data-item="arrive"]').click()
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -40)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta < -0.1).toBe(true)
  assert.equal((await stripLook(page, 'arrive')).dimmed, false)
  assert.equal(calls.strips.filter(s => s === '11x12').length, 1)
  await shot(page, 'strips-failed')
})

test('with reduced motion the frames take the place of the thumbnail at once', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  let arrived
  const held = new Promise(resolve => { arrived = resolve })
  const { page } = await boot(t, { strips: () => held })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.evaluate(() => {
    window.runs = 0
    document.addEventListener('transitionrun', e => { if (e.target.matches?.('[data-frames], [data-thumbs]')) window.runs++ })
  })
  await page.waitForTimeout(120)
  arrived()
  await expect.poll(async () => (await stripLook(page, 'arrive')).shown).toBe(1)
  assert.equal(await page.evaluate(() => window.runs), 0)
})

test('frames that came earlier are simply there when their take is picked again', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  let arrived
  const held = new Promise(resolve => { arrived = resolve })
  const { page } = await boot(t, { strips: async id => { await held; return id === 12 ? 'failed' : null } })
  await page.locator('[data-item="arrive"]').click()
  // They come while a take without frames is in their place.
  await page.locator('[data-take="a2"]').click()
  await page.waitForTimeout(120)
  arrived()
  await expect(page.locator('[data-item="stalls"] [data-frames]')).toBeVisible()
  await expect.poll(async () => (await stripLook(page, 'arrive')).dimmed).toBe(false)
  await page.waitForTimeout(300)
  assert.equal((await stripLook(page, 'arrive')).frames, false)
  await page.evaluate(() => {
    window.fades = 0
    document.addEventListener('transitionrun', e => { if (e.target.hasAttribute?.('data-frames')) window.fades++ })
  })
  await page.locator('[data-take="a1"]').click()
  await expect.poll(async () => (await stripLook(page, 'arrive')).shown).toBe(1)
  await page.waitForTimeout(100)
  assert.equal(await page.evaluate(() => window.fades), 0)
})

// ---- trimming, keys, undo, state that survives, reorder, the viewer --------------------------

const ARRIVE_START = 1
const shot = async (page, name) => {
  if (!SHOTS) return
  mkdirSync(SHOTS, { recursive: true })
  await page.locator('[data-testid="artifact-stage"]').screenshot({ path: join(SHOTS, `${name}.png`) })
}
const box = async (page, id) => page.locator(`[data-item="${id}"]`).boundingBox()
const lastEdits = calls => calls.timeline.at(-1)
async function dragBy(page, locator, dx, dy = 0, { release = true, steps = 8 } = {}) {
  const b = await locator.boundingBox()
  const x = b.x + b.width / 2
  const y = b.y + b.height / 2
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x + dx, y + dy, { steps })
  if (release) await page.mouse.up()
}

test('a trim shows its result while dragging, and lands exactly there', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await seekTo(page, 0.5)
  const card0 = await box(page, 'title-card')
  const arrive0 = await box(page, 'arrive')
  const stalls0 = await box(page, 'stalls')
  const lantern0 = await box(page, 'lantern')
  const before = calls.timeline.length
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -60, 0, { release: false })
  // While dragging: the shot is shorter and everything after it has moved up by as much.
  const arriveD = await box(page, 'arrive')
  const stallsD = await box(page, 'stalls')
  const lanternD = await box(page, 'lantern')
  const shrink = arrive0.width - arriveD.width
  assert.ok(shrink > 45 && shrink < 75, `shrank ${shrink}`)
  assert.ok(Math.abs(arriveD.x - arrive0.x) < 0.5)
  assert.ok(Math.abs(stalls0.x - stallsD.x - shrink) <= 1, `stalls moved ${stalls0.x - stallsD.x}`)
  assert.ok(Math.abs(lantern0.x - lanternD.x - shrink) <= 1, `lantern moved ${lantern0.x - lanternD.x}`)
  await expect(page.getByTestId('production-readout')).toContainText('−')
  // The picture shows the trimmed shot's edge, though the playhead is on the title card.
  await expect.poll(async () => near(await colorAt(page), COLORS[11])).toBe(true)
  assert.equal(calls.timeline.length, before)
  await shot(page, 'trim-drag')
  await page.mouse.up()
  await expect.poll(() => calls.timeline.length).toBe(before + 1)
  const out = lastEdits(calls).overrides.arrive.out_delta
  assert.equal(lastEdits(calls).overrides.arrive.trim_take, 'a1')
  // On whole frames.
  assert.ok(Math.abs(out * 24 - Math.round(out * 24)) < 1e-3, `out_delta ${out}`)
  // After the server answers, nothing moves: the scale is the same and the blocks are where the preview put them.
  await page.waitForTimeout(250)
  const card1 = await box(page, 'title-card')
  assert.ok(Math.abs(card1.width - card0.width) < 0.5)
  assert.ok(Math.abs((await box(page, 'arrive')).width - arriveD.width) <= 1)
  assert.ok(Math.abs((await box(page, 'stalls')).x - stallsD.x) <= 1)
  assert.ok(Math.abs((await box(page, 'lantern')).x - lanternD.x) <= 1)
  // The playhead is inside the trimmed shot, at its new end.
  const end = ARRIVE_START + 3 + out
  const now = await timeNow(page)
  assert.ok(now <= end && now >= end - 0.1, `playhead at ${now}, end ${end}`)

  // A drag that changes nothing records nothing.
  const n = calls.timeline.length
  const handle = page.locator('[data-edge-of="arrive"][data-edge="end"]')
  const hb = await handle.boundingBox()
  await page.mouse.move(hb.x + hb.width / 2, hb.y + hb.height / 2)
  await page.mouse.down()
  await page.mouse.move(hb.x + hb.width / 2 - 2, hb.y + hb.height / 2, { steps: 2 })
  await page.mouse.move(hb.x + hb.width / 2, hb.y + hb.height / 2, { steps: 2 })
  await page.mouse.up()
  await page.waitForTimeout(300)
  assert.equal(calls.timeline.length, n, JSON.stringify(calls.timeline.slice(n - 1)))
  assert.equal(calls.draftPuts.at(-1)?.overrides?.arrive?.out_delta, out)
})

test('each join has two handles of its own, whatever is selected', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="stalls"]').click()
  const out = await page.locator('[data-edge-of="arrive"][data-edge="end"]').boundingBox()
  const into = await page.locator('[data-edge-of="stalls"][data-edge="start"]').boundingBox()
  // Side by side, never on top of each other.
  assert.ok(into.x + into.width <= out.x + 0.5 || out.x + out.width <= into.x + 0.5, `${JSON.stringify(out)} ${JSON.stringify(into)}`)
  // The dissolve is drawn over the join, as long as it lasts.
  await expect(page.locator('[data-join="stalls"]')).toHaveAttribute('data-kind', 'dissolve')
  const mb = await page.locator('[data-join-span="stalls"]').boundingBox()
  const pps = (await box(page, 'arrive')).width / 3
  assert.ok(Math.abs(mb.width - (10 / 24) * pps) < 2, `marker ${mb.width}`)
  // With Stalls selected, the outgoing handle still trims Arrive.
  const before = calls.timeline.length
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -30)
  await expect.poll(() => calls.timeline.length).toBe(before + 1)
  assert.ok(lastEdits(calls).overrides.arrive.out_delta < 0)
  assert.equal(lastEdits(calls).overrides.stalls?.in_delta, undefined)
  // And the incoming handle trims Stalls' start; the rest closes up.
  await dragBy(page, page.locator('[data-edge-of="stalls"][data-edge="start"]'), 25)
  await expect.poll(() => lastEdits(calls).overrides.stalls?.in_delta > 0).toBe(true)
  assert.equal(lastEdits(calls).overrides.stalls.trim_take, 's1')
})

test('an end dragged past its clip holds the last frame', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.getByTestId('production-fit').click()
  await dragBy(page, page.locator('[data-edge-of="stalls"][data-edge="end"]'), 50, 0, { release: false })
  await expect(page.getByTestId('production-readout')).toContainText('last frame held')
  await expect(page.locator('[data-item="stalls"] [data-frozen]')).toBeVisible()
  await page.mouse.up()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.freeze > 0).toBe(true)
  const freeze = lastEdits(calls).overrides.stalls.freeze
  assert.ok(Math.abs(freeze * 24 - Math.round(freeze * 24)) < 1e-3)
  await expect(page.locator('[data-item="stalls"] [data-frozen]')).toBeVisible()
  await page.locator('[data-item="stalls"]').click()
  await expect(page.getByTestId('production-timing')).toContainText('Last frame held')
  await shot(page, 'frozen')
})

test('a dragged edge snaps to the playhead', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await seekTo(page, 2.9)
  const playhead = await page.getByTestId('production-playhead').boundingBox()
  const at = await timeNow(page)
  const handle = page.locator('[data-edge-of="arrive"][data-edge="end"]')
  const hb = await handle.boundingBox()
  await page.mouse.move(hb.x + hb.width / 2, hb.y + hb.height / 2)
  await page.mouse.down()
  // The end edge is the handle's right side: bring it to 3px past the playhead.
  const dx = playhead.x + playhead.width / 2 + 3 - (hb.x + hb.width)
  await page.mouse.move(hb.x + hb.width / 2 + dx, hb.y + hb.height / 2, { steps: 8 })
  await page.mouse.up()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta != null).toBe(true)
  const end = ARRIVE_START + 3 + lastEdits(calls).overrides.arrive.out_delta
  assert.ok(Math.abs(end - at) <= 1 / 24, `end ${end}, playhead ${at}`)
})

test('undo and redo take back every hand edit, one gesture at a time', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="arrive"]').click()
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -40)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta < 0).toBe(true)
  await openTab(page, 'sound')
  await page.getByTestId('production-sound').locator('[role="switch"]').click()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.mute).toBe(true)
  const mod = process.platform === 'darwin' ? 'Meta' : 'Control'
  await page.keyboard.press(`${mod}+z`)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.mute).toBe(undefined)
  assert.ok(lastEdits(calls).overrides.arrive.out_delta < 0)
  await page.keyboard.press(`${mod}+z`)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta).toBe(undefined)
  await expect(page.getByTestId('production-undo')).toBeDisabled()
  await page.keyboard.press(`${mod}+Shift+z`)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta < 0).toBe(true)
  await page.keyboard.press('Control+y')
  await expect.poll(() => lastEdits(calls).overrides.arrive?.mute).toBe(true)
  await expect(page.getByTestId('production-redo')).toBeDisabled()
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.mute).toBe(undefined)
  await page.getByTestId('production-redo').click()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.mute).toBe(true)

  // A burst of typing is one step.
  await page.locator('[data-item="title"]').click()
  const words = page.getByTestId('production-words')
  await words.click()
  await words.press('End')
  await page.keyboard.type(' late', { delay: 20 })
  await page.waitForTimeout(450)
  await page.keyboard.type(' at night', { delay: 20 })
  await expect.poll(() => lastEdits(calls).overrides.title?.text).toBe('Night market late at night')
  // In a field the keys are the field's: this undoes typing in the box, not an edit.
  const n = calls.timeline.length
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).overrides.title?.text).toBe(undefined)
  assert.equal(calls.timeline.length, n + 1)
  await expect(words).toHaveValue('Night market')
})

test('the keys move through the video, never while typing', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.getByTestId('production-ruler').hover()
  await page.keyboard.press('Home')
  await expect.poll(() => timeNow(page)).toBe(0)
  await page.keyboard.press('ArrowRight')
  await expect(page.getByTestId('production-time')).toContainText('0:00.04')
  await page.keyboard.press('Shift+ArrowRight')
  await expect(page.getByTestId('production-time')).toContainText('0:01.04')
  await page.keyboard.press('ArrowDown')
  await expect(page.getByTestId('production-time')).toContainText('0:03.58')
  await page.keyboard.press('ArrowUp')
  await expect(page.getByTestId('production-time')).toContainText('0:01.00')
  await page.keyboard.press('ArrowLeft')
  await expect(page.getByTestId('production-time')).toContainText('0:00.96')
  await page.keyboard.press('End')
  await expect(page.getByTestId('production-time')).toContainText('0:08.08 /')
  await page.keyboard.press('Home')
  await page.keyboard.press('l')
  await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible()
  await page.keyboard.press('k')
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeVisible()

  // Space on a focused strip button plays once; it does not also click the button.
  await page.keyboard.press('Home')
  await page.locator('[data-item="lantern"]').focus()
  await page.keyboard.press('Space')
  await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible()
  await page.waitForTimeout(300)
  await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible()
  assert.equal(await page.evaluate(() => document.querySelector('[data-testid="production-selection"]').textContent.includes('Lantern')), false)
  await page.keyboard.press('k')

  // Typing in a field keeps its keys.
  await page.locator('[data-item="title"]').click()
  const t0 = await timeNow(page)
  await page.getByTestId('production-words').click()
  await page.keyboard.press('ArrowLeft')
  await page.keyboard.press('Home')
  await page.keyboard.press('Delete')
  await expect.poll(() => lastEdits(calls).overrides.title?.text).toBe('ight market')
  assert.equal(await timeNow(page), t0)

  // Delete removes the selected shot; the panel lists it to put back.
  await page.locator('[data-item="stalls"]').click()
  await page.getByTestId('production-strip').hover()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastEdits(calls).overrides.stalls?.hidden).toBe(true)
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await openTab(page, 'video')
  await expect(page.getByTestId('production-removed')).toContainText('Stalls')
  await page.getByTestId('production-removed').getByRole('button', { name: 'Put back' }).click()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.hidden).toBe(undefined)
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(1)
})

test('the place, the zoom and undo survive a rebuild and a saved version', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { width: 860 })
  await page.locator('[data-item="arrive"]').click()
  await dragBy(page, page.locator('[data-edge-of="arrive"][data-edge="end"]'), -40)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta < 0).toBe(true)
  await page.getByTestId('production-toolbar').getByRole('button', { name: 'Zoom in' }).click()
  await page.getByTestId('production-toolbar').getByRole('button', { name: 'Zoom in' }).click()
  await page.locator('[data-item="stalls"]').click()
  await page.getByTestId('production-strip').evaluate(el => { el.scrollLeft = 140 })
  await page.getByTestId('production-strip').hover()
  await page.keyboard.press('ArrowRight')
  const read = async () => ({
    time: await page.getByTestId('production-time').innerText(),
    selected: await page.getByTestId('production-selected-name').innerText(),
    width: Math.round((await box(page, 'arrive')).width),
    scroll: await page.getByTestId('production-strip').evaluate(el => el.scrollLeft),
  })
  const was = await read()
  assert.equal(was.selected, 'Stalls')
  const viewer = await page.getByTestId('production-viewer').elementHandle()
  await page.evaluate(() => window.stage.remount())
  await expect.poll(() => page.getByTestId('production-viewer').evaluate((el, old) => el !== old, viewer)).toBe(true)
  await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  await expect.poll(read).toEqual(was)
  await expect(page.getByTestId('production-undo')).toBeEnabled()

  // Saving a version moves the editor to the new media; the place and the steps come along.
  await page.getByTestId('production-save').click()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await expect.poll(() => calls.timeline.length > 0 && page.evaluate(() => document.querySelector('[data-testid="production-save-row"]') === null)).toBe(true)
  await expect.poll(() => page.evaluate(() => window.stage.shown())).toBe(101)
  await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  await expect.poll(read).toEqual(was)
  // Undo after saving takes the trim back to the program's, over the new version.
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta).toBe(null)
  await expect.poll(async () => Math.round((await box(page, 'arrive'))?.width || 0)).toBeGreaterThan(was.width)
  await expect(page.getByTestId('production-save')).toBeVisible()
})

test('dragging a shot along the strip changes the order', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  const arrive0 = await box(page, 'arrive')
  const stalls0 = await box(page, 'stalls')
  const dx = (arrive0.x + arrive0.width / 2 - 10) - (stalls0.x + stalls0.width / 2)
  await dragBy(page, page.locator('[data-item="stalls"]'), dx, 0, { release: false, steps: 12 })
  await expect(page.getByTestId('production-insert')).toBeVisible()
  // Arrive makes room: it now starts after Stalls would end.
  assert.ok((await box(page, 'arrive')).x > arrive0.x + 20)
  await shot(page, 'reorder-drag')
  await page.mouse.up()
  await expect.poll(() => lastEdits(calls).order).toEqual(['title-card', 'stalls', 'arrive', 'lantern'])
  await expect.poll(async () => (await box(page, 'stalls')).x < (await box(page, 'arrive')).x).toBe(true)
  await expect(page.getByTestId('production-insert')).toHaveCount(0)
  // Its menu moves it too: back where the program had it, nothing is left to save.
  await page.locator('[data-item="stalls"]').click({ button: 'right' })
  await page.getByText('Move right', { exact: true }).click()
  await expect.poll(() => lastEdits(calls).order).toBe(undefined)
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await expect.poll(async () => (await box(page, 'stalls')).x > (await box(page, 'arrive')).x).toBe(true)
})

test('the picture and the words can be dragged into place in the viewer', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  // The caption: a click on the words themselves selects them, outlined where
  // they are drawn; another goes to the words; dragging places them.
  await page.locator('[data-item="caption"]').click()
  await seekTo(page, 4.8)
  const outline = page.getByTestId('production-text-outline')
  await expect(outline).toBeVisible()
  const words = await outline.boundingBox()
  await page.locator('[data-item="stalls"]').click()
  await seekTo(page, 4.8)
  await expect(outline).toHaveCount(0)
  await page.mouse.click(words.x + words.width / 2, words.y + words.height / 2)
  await expect(outline).toBeVisible()
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeVisible()
  await page.mouse.click(words.x + words.width / 2, words.y + words.height / 2)
  await expect(page.getByTestId('production-words')).toBeFocused()
  await shot(page, 'text-selected')
  await dragBy(page, outline, 30, -20)
  await expect.poll(() => lastEdits(calls).overrides.caption?.position != null).toBe(true)
  const [x, y] = lastEdits(calls).overrides.caption.position
  assert.ok(x > 0.52 && y < 0.51, `placed at ${x}, ${y}`)
  // A click without a drag still plays.
  await page.getByTestId('production-viewer').click({ position: { x: 10, y: 10 } })
  await expect(page.getByRole('button', { name: 'Pause' })).toBeVisible()
  await page.getByRole('button', { name: 'Pause' }).click()

  // Zoomed in, a shot's picture moves with the pointer.
  await page.locator('[data-item="arrive"]').click()
  await openTab(page, 'look')
  await page.getByTestId('production-picture').locator('[role="button"]').click()
  const input = page.locator('.editor-picker input[type="text"]')
  await input.fill('2')
  await input.press('Enter')
  await expect.poll(() => lastEdits(calls).overrides.arrive?.frame?.zoom).toBe(2)
  // Once the zoomed picture is back, it can be grabbed.
  await expect(page.getByTestId('production-viewer')).toHaveClass(/cursor-grab/)
  await dragBy(page, page.getByTestId('production-viewer'), 40, 0)
  await expect.poll(() => lastEdits(calls).overrides.arrive?.frame?.x < 0).toBe(true)
  assert.equal(lastEdits(calls).overrides.arrive.frame.zoom, 2)
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeVisible()
})

test('the wheel scrolls the strip, and zooms toward the pointer with Ctrl or Alt', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page } = await boot(t)
  const strip = page.getByTestId('production-strip')
  const sb = await strip.boundingBox()
  for (const key of ['Alt', 'Control']) {
    await page.getByTestId('production-fit').click()
    await expect.poll(() => strip.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    const stalls0 = await box(page, 'stalls')
    const px = stalls0.x + stalls0.width / 2
    await page.mouse.move(px, stalls0.y + 10)
    await page.keyboard.down(key)
    await page.mouse.wheel(0, -300)
    await page.keyboard.up(key)
    await expect.poll(async () => (await box(page, 'stalls')).width).toBeGreaterThan(stalls0.width * 1.5)
    // The time under the pointer stays under it.
    const stalls1 = await box(page, 'stalls')
    const frac0 = (px - stalls0.x) / stalls0.width
    const frac1 = (px - stalls1.x) / stalls1.width
    assert.ok(Math.abs(frac0 - frac1) < 0.03, `${key}: ${frac0} vs ${frac1}`)
  }
  // A plain wheel scrolls sideways.
  const scroll = await strip.evaluate(el => el.scrollLeft)
  await page.mouse.move(sb.x + 40, sb.y + 40)
  await page.mouse.wheel(0, 120)
  await expect.poll(() => strip.evaluate(el => el.scrollLeft)).toBeGreaterThan(scroll)
  // Alt zooms over the glyphs and the dope sheet too.
  await page.getByTestId('production-keyframes').click()
  for (const over of [page.locator('[data-mute="main"]'), page.getByTestId('production-dope-labels'), page.getByTestId('production-dope-empty')]) {
    const { width } = await box(page, 'stalls')
    const at = await over.boundingBox()
    await page.mouse.move(Math.max(at.x, 0) + 60, at.y + 10)
    await page.keyboard.down('Alt')
    await page.mouse.wheel(0, -40)
    await page.keyboard.up('Alt')
    await expect.poll(async () => (await box(page, 'stalls')).width).toBeGreaterThan(width * 1.05)
  }
  // Fit shows the whole video again.
  await page.getByTestId('production-fit').click()
  await expect.poll(() => strip.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
})

test('with more tracks than fit they scroll, and the bar under them stays on screen', { timeout: 120000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  for (const height of [700, 480]) {
    const { page, calls } = await boot(t, { height, layers: 16 })
    const strip = page.getByTestId('production-strip')
    const rect = locator => locator.evaluate(el => { const r = el.getBoundingClientRect(); return { top: r.top, bottom: r.bottom, height: r.height } })
    const row = id => rect(page.locator(`[data-row="${id}"]`))
    const barFits = async () => {
      const [bar, stage, tracks, picture] = await Promise.all(['production-toolbar', 'production-stage', 'production-strip', 'production-viewer'].map(id => rect(page.getByTestId(id))))
      assert.ok(bar.bottom <= stage.bottom && bar.top >= tracks.bottom - 0.5, `${height}: ${JSON.stringify({ bar, stage, tracks })}`)
      assert.ok(picture.height > stage.height * 0.25, `${height}: ${JSON.stringify({ picture, stage })}`)
    }
    await barFits()
    const [ruler, shots] = [await rect(page.getByTestId('production-ruler')), await row('main')]
    const inView = async id => { const r = await row(id); return r.top >= ruler.bottom - 1 && r.bottom <= (await rect(strip)).bottom + 1 }
    assert.equal(await inView('main'), true)
    assert.equal(await inView('voice'), false)

    // A plain wheel scrolls the tracks to the last one, over the glyphs as well; the ruler and the shots stay in view.
    await page.locator('[data-item="layer-1"]').hover()
    await page.mouse.wheel(0, 60)
    await expect.poll(() => strip.evaluate(el => el.scrollTop)).toBe(60)
    assert.deepEqual(await row('main'), shots)
    const glyphs = await page.getByTestId('production-glyphs').boundingBox()
    await page.mouse.move(glyphs.x + 8, glyphs.y + 40)
    await page.mouse.wheel(0, 2000)
    await expect.poll(() => inView('voice')).toBe(true)
    assert.equal(await inView('main'), true)
    assert.deepEqual(await rect(page.getByTestId('production-ruler')), ruler)
    // Each glyph is beside its track.
    for (const id of ['main', 'voice']) await expect.poll(async () => Math.abs((await rect(page.locator(`[data-mute="${id}"]`))).top - (await row(id)).top)).toBeLessThan(1)

    // What is taken hold of there is what moves.
    await dragBy(page, page.locator('[data-item="music"]'), 60, 0)
    await expect.poll(() => Object.keys(lastEdits(calls)?.overrides || {})).toEqual(['music'])

    // Zoom works, and Shift and scroll goes along the video.
    const { width } = await box(page, 'arrive')
    await page.getByRole('button', { name: 'Zoom in' }).click()
    await expect.poll(async () => (await box(page, 'arrive')).width).toBeGreaterThan(width * 1.4)
    await strip.evaluate(el => { el.scrollLeft = 0 })
    const down = await strip.evaluate(el => el.scrollTop)
    await page.locator('[data-item="arrive"]').hover()
    await page.keyboard.down('Shift')
    await page.mouse.wheel(0, 120)
    await page.keyboard.up('Shift')
    await expect.poll(() => strip.evaluate(el => el.scrollLeft)).toBeGreaterThan(50)
    assert.equal(await strip.evaluate(el => el.scrollTop), down)

    await page.getByTestId('production-keyframes').click()
    await expect(page.getByTestId('production-dope-sheet')).toBeVisible()
    await barFits()
  }
})

test('on a phone held sideways the bar stays on screen, an error and all, and what is not in view is scrolled to only when picked', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { width: 840, height: 330, touch: true, layers: 12 })
  const strip = page.getByTestId('production-strip')
  const top = () => strip.evaluate(el => el.scrollTop)
  const over = () => page.evaluate(() => document.querySelector('[data-testid="production-toolbar"]').getBoundingClientRect().bottom - document.querySelector('[data-testid="production-stage"]').getBoundingClientRect().bottom)
  await page.getByTestId('production-panel-close').click()
  await expect.poll(over).toBeLessThanOrEqual(0)

  // Muting a track does not go back to the part that is selected.
  await strip.evaluate(el => { el.scrollTop = el.scrollHeight })
  const end = await top()
  assert.ok(end > 100)
  const asked = calls.timeline.length
  await page.locator('[data-mute="voice"]').click()
  await expect.poll(() => calls.timeline.length).toBeGreaterThan(asked)
  await page.waitForTimeout(300)
  assert.equal(await top(), end)
  // The way to more, reached by key, comes into view with the shots.
  await page.getByTestId('production-keyframes').click()
  const glyph = () => page.getByTestId('production-add-end').locator('svg').evaluate(el => { const r = el.getBoundingClientRect(); return [r.top + 1, r.bottom - 1].every(y => el.parentElement.contains(document.elementFromPoint((r.left + r.right) / 2, y))) })
  // Whether there is room for all of the shots or not, from where their middle is exactly at the lower edge, or at the ruler.
  for (const [height, edge] of [[435, 1], [435, 0], [330, 1]]) {
    await page.evaluate(height => { window.stage.height.value = height }, height)
    await expect.poll(() => page.getByTestId('production-stage').evaluate(el => el.clientHeight)).toBe(height - 61)
    await page.getByTestId('production-undo').focus()
    await strip.evaluate((el, edge) => { const row = el.querySelector('[data-row="main"]'); el.scrollTop = row.offsetTop + row.offsetHeight / 2 - (edge ? el.clientHeight : 28) }, edge)
    await expect.poll(glyph).toBe(false)
    await page.keyboard.press('Shift')
    await page.getByTestId('production-add-end').focus()
    await expect.poll(glyph).toBe(true)
  }

  await page.route('**/timeline', route => route.fulfill({ json: { ok: false, error: 'The timeline could not be made from this program. '.repeat(8), line: 3 } }))
  await page.locator('[data-mute="main"]').click()
  await expect(page.getByTestId('production-error')).toBeVisible()
  if (SHOTS) await page.screenshot({ path: join(SHOTS, 'stage-sideways-error.png') })
  await expect.poll(over).toBeLessThanOrEqual(0)
})

test('a transition keeps its length through a cut and back, and says when it was shortened', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-join="stalls"]').click()
  const tr = page.getByTestId('production-transition')
  await tr.locator('[data-segment="cut"]').click()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.transition?.kind).toBe('cut')
  await tr.locator('[data-segment="dissolve"]').click()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.transition).toEqual({ kind: 'dissolve', duration: 0.4 })
  // Lantern's dip has room for 0.3 s; Arrive shortened to almost nothing leaves Stalls' dissolve no room.
  await page.locator('[data-item="lantern"]').click()
  await expect(page.getByTestId('production-shortened')).toHaveCount(0)
  await dragBy(page, page.locator('[data-edge-of="stalls"][data-edge="end"]'), -400)
  await page.locator('[data-join="lantern"]').click()
  await expect(page.getByTestId('production-shortened')).toContainText('too short for a dip')
  await page.locator('[data-join="stalls"]').click()
  await expect(page.getByTestId('production-shortened')).toContainText('Shortened to fit')
  await openTab(page, 'video')
  await expect(page.getByTestId('production-warnings')).toContainText('“Lantern”')
})

test('a portrait video keeps the panel beside it and the picture large', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page } = await boot(t, { width: 760, height: 700, portrait: true })
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-panel', 'beside')
  const v = await page.getByTestId('production-viewer').boundingBox()
  // Exactly the video's shape.
  assert.ok(Math.abs(v.width / v.height - 180 / 320) < 0.002, `${v.width}x${v.height}`)
  assert.ok(v.height > 360, `picture ${v.height} tall`)
  await shot(page, 'portrait-760')
})

test('a shot is split at the playhead, and words are added over it and typed at once', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  await seekTo(page, 2.5)
  await expect(page.getByTestId('production-split')).toBeEnabled()
  await page.keyboard.press('s')
  await expect.poll(() => Object.values(lastEdits(calls).added || {})[0]?.piece_of).toBe('arrive')
  const piece = Object.values(lastEdits(calls).added)[0]
  assert.ok(Math.abs(piece.src[0] - 1.5) < 0.1 && piece.src[1] === 3, JSON.stringify(piece))
  assert.ok(Math.abs(lastEdits(calls).overrides.arrive.out_delta + 1.5) < 0.1)
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).added).toBe(undefined)
  assert.deepEqual(lastEdits(calls).overrides, {})

  await page.getByTestId('production-add').click()
  await page.getByTestId('production-add-menu').getByRole('button', { name: 'Text' }).click()
  await page.locator('[data-add="caption"]').click()
  await expect.poll(() => Object.values(lastEdits(calls).added || {})[0]).toEqual({ kind: 'text', style: 'caption', over: 'arrive', text: 'Caption' })

  // Words and sound can be taken out like a shot.
  await page.locator('[data-item="music"]').click()
  await page.keyboard.press('Delete')
  await expect.poll(() => lastEdits(calls).overrides.music?.hidden).toBe(true)
})

test('a sound is dragged along the video', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  await dragBy(page, page.locator('[data-item="music"]'), 60)
  await expect.poll(() => lastEdits(calls).overrides.music?.shift > 0.1).toBe(true)
  await dragBy(page, page.locator('[data-edge-of="music"][data-edge="end"]'), -50)
  await expect.poll(() => lastEdits(calls).overrides.music?.out_delta < -0.1).toBe(true)
})

test('changes can be saved as a new video', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  await page.locator('[data-item="stalls"]').click()
  await page.keyboard.press('Delete')
  await page.getByTestId('production-save-more').click()
  await page.getByText('Save as a new video', { exact: true }).click()
  await expect.poll(() => calls.revisions.at(-1)?.as_new_asset).toBe(true)
  await expect(page.getByTestId('production-save')).toHaveCount(0)
})

test('Q and W trim the selected shot to the playhead, and Ctrl D copies it', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  await page.locator('[data-item="arrive"]').click()
  await seekTo(page, 2)
  await page.keyboard.press('q')
  await expect.poll(() => Math.abs((lastEdits(calls).overrides.arrive?.in_delta ?? 0) - 1) < 0.1).toBe(true)
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).overrides).toEqual({})
  await seekTo(page, 2)
  await page.keyboard.press('w')
  await expect.poll(() => (lastEdits(calls).overrides.arrive?.out_delta ?? 0) < -1).toBe(true)
  await page.keyboard.press('Control+d')
  await expect.poll(() => Object.values(lastEdits(calls).added || {})[0]?.after).toBe('arrive')
})

test('several shots picked together are changed and removed together', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="arrive"]').click()
  await page.locator('[data-item="lantern"]').click({ modifiers: ['Shift'] })
  await expect(page.getByTestId('production-selected-name')).toHaveText('3 shots')
  await page.getByTestId('production-transition').locator('[data-segment="wipe"]').click()
  await expect.poll(() => ['arrive', 'stalls', 'lantern'].map(id => lastEdits(calls).overrides[id]?.transition?.kind)).toEqual(['wipe', 'wipe', 'wipe'])
  // One gesture, one step back.
  await page.getByTestId('production-undo').click()
  await expect.poll(() => lastEdits(calls).overrides).toEqual({})
  await page.locator('[data-item="stalls"]').click({ modifiers: ['Control'] })
  await expect(page.getByTestId('production-selected-name')).toHaveText('2 shots')
  await page.keyboard.press('Delete')
  await expect.poll(() => Object.keys(lastEdits(calls).overrides).sort()).toEqual(['arrive', 'lantern'])
  assert.equal(lastEdits(calls).overrides.arrive.hidden, true)
})

test('words have a look, and the video a shape', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false, width: 760 })
  await page.locator('[data-item="caption"]').click()
  // The words are typed in the bar; Enter is done with them.
  await page.getByTestId('production-words').fill('Fresh every night')
  await page.getByTestId('production-words').press('Enter')
  await expect.poll(() => lastEdits(calls).overrides.caption?.text).toBe('Fresh every night')
  await page.locator('[data-group="text"]').first().click()
  await page.getByTestId('production-look').locator('[data-look="pill"]').click()
  await page.getByTestId('production-font').getByRole('button', { name: 'Display' }).click()
  await page.getByTestId('production-look').locator('[data-font="Bangers"]').click()
  await expect.poll(() => lastEdits(calls).overrides.caption).toMatchObject({ look: 'pill', style: { font: 'Bangers' } })
  await page.getByTestId('production-panel-open').click()
  await openTab(page, 'video')
  await page.locator('[data-shape="9:16"]').click()
  await expect.poll(() => lastEdits(calls).params['@shape']).toEqual([180, 320])
  // Larger, in the shape it has now, and that size stays when the shape goes back.
  await page.locator('[data-size="1080"]').click()
  await expect.poll(() => lastEdits(calls).params['@shape']).toEqual([1080, 1920])
  await openTab(page, 'video')
  await page.locator('[data-shape="16:9"]').click()
  await expect.poll(() => lastEdits(calls).params['@shape']).toEqual([1920, 1080])
  await page.locator('[data-size="180"]').click()
  await expect.poll(() => lastEdits(calls).params?.['@shape']).toBeUndefined()
})

test('parts are copied, looped and given their own sound', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false, width: 760 })
  await page.locator('[data-item="stalls"]').click()
  await page.keyboard.press('Control+c')
  await page.locator('[data-item="lantern"]').click()
  await page.keyboard.press('Control+v')
  await expect.poll(() => Object.values(lastEdits(calls)?.added || {}).map(a => [a.slot, a.after])).toEqual([['stalls', 'lantern']])
  await page.locator('[data-item="stalls"]').click({ button: 'right' })
  await page.getByText('Loop this part').click()
  await expect(page.getByTestId('production-loop-range')).toBeVisible()
  await page.getByRole('button', { name: 'Loop', exact: true }).click()
  await expect(page.getByTestId('production-loop-range')).toHaveCount(0)
})

test('Done saves what was changed, and the file is always what is on screen', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  // Nothing changed: Done only goes back to watching.
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  assert.equal(calls.revisions.length, 0)

  await page.getByTestId('production-edit').click()
  await page.locator('[data-item="stalls"]').click()
  await page.keyboard.press('Delete')
  await expect(page.getByTestId('production-save')).toBeVisible()
  const files = []
  const asked = []
  page.on('request', r => { asked.push(r.url()) })
  await page.exposeFunction('fileAsked', url => { files.push(url) })
  await page.evaluate(() => { HTMLAnchorElement.prototype.click = function () { window.fileAsked(this.href) } })
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await expect.poll(() => files.length).toBe(1)
  assert.equal(calls.revisions.length, 1)
  assert.ok([...files, ...asked].some(u => /media\/101\/file/.test(u)), files.join())

  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await page.locator('[data-item="lantern"]').click()
  await page.keyboard.press('Delete')
  await expect(page.getByTestId('production-save')).toBeVisible()
  await page.getByTestId('production-done').click()
  await expect.poll(() => calls.revisions.length).toBe(2)
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  await expect(page.getByTestId('production-save')).toHaveCount(0)
})

test('a part removed in a saved version is put back after it is opened again', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  // A version saved with a shot removed, opened in a fresh editor: the removal is saved, not in the draft.
  const { page, calls } = await boot(t, { panel: false, saved: { overrides: { stalls: { hidden: true } }, takes: {}, params: {} } })
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await page.locator('[data-item="arrive"]').click()
  if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
  await openTab(page, 'video')
  await page.getByTestId('production-removed').getByRole('button', { name: 'Put back' }).click()
  await expect.poll(() => lastEdits(calls)?.overrides?.stalls).toEqual({ hidden: null })
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(1)
})

test('what is changed while a version is saved is in the next one, and a file asked for after it has it', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="stalls"]').click()
  await page.keyboard.press('Delete')
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await page.locator('[data-item="lantern"]').click()
  await page.keyboard.press('Delete')
  await expect(page.locator('[data-item="lantern"]')).toHaveCount(0)
  // The file is what was on screen when it was asked for: the lantern was still there.
  const file = page.waitForRequest(r => /\/media\/101\/file/.test(r.url()))
  rendered()
  await file
  assert.equal(calls.revisions.length, 1)
  const next = page.waitForRequest(r => /\/media\/102\/file/.test(r.url()))
  await expect.poll(() => page.evaluate(() => window.stage.shown())).toBe(101)
  await expect(page.locator('[data-item="lantern"]')).toHaveCount(0)
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await next
  assert.equal(calls.revisions.length, 2)
  assert.equal(calls.revisions[1].edits.overrides.lantern.hidden, true)

  // Saved, and asked for before the chat shows the new version: still the new one.
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await page.evaluate(() => { window.stage.showAfter.value = 1500 })
  await page.locator('[data-item="arrive"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+d')
  const newest = page.waitForRequest(r => /\/media\/103\/file/.test(r.url()))
  await page.getByTestId('production-save').click()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(3)
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await newest
  assert.equal(calls.revisions.length, 3)

  // Changed again before the new version shows: its file has both.
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await page.locator('[data-item="arrive"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+d')
  await page.getByTestId('production-save').click()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(4)
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+d')
  const both = page.waitForRequest(r => /\/media\/105\/file/.test(r.url()))
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await both
  assert.equal(calls.saves.at(-1), 104)
})

test('a deletion undone while it is saved is undone after it', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="stalls"]').click()
  await page.keyboard.press('Delete')
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await page.getByTestId('production-done').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await page.getByTestId('production-undo').click()
  await expect(page.locator('[data-item="stalls"]')).toBeVisible()
  rendered()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await expect(page.locator('[data-item="stalls"]')).toBeVisible()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'edit')
  await expect(page.getByTestId('production-save')).toBeVisible()
})

test('a shot moves over its picture and has its colors adjusted, for one shot or all', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { width: 1100 })
  await page.locator('[data-item="lantern"]').click()
  const panel = page.getByTestId('production-panel')
  await openTab(page, 'look')
  await panel.getByRole('button', { name: 'Zoom in', exact: true }).click()
  await expect.poll(() => lastEdits(calls).overrides.lantern?.move).toEqual({ kind: 'in' })
  await expect(panel.getByRole('slider', { name: 'How far' })).toHaveAttribute('aria-valuetext', '15%')

  const zoom = () => page.evaluate(() => Math.max(1, ...[...document.querySelectorAll('[data-testid="production-viewer"] div')].map(d => Number(/scale\(([\d.]+)\)/.exec(d.style.transform)?.[1] || 1))))
  await page.keyboard.press('End')
  // Halfway through the shot: at its start the picture has hardly moved yet.
  await seekTo(page, 7.1)
  await expect.poll(zoom).toBeGreaterThan(1.03)

  await page.locator('[data-item="lantern"]').click()
  const before = await colorAt(page)
  const slider = panel.getByRole('slider', { name: 'Saturation' })
  await slider.scrollIntoViewIfNeeded()
  const b = await steadyBox(slider)
  await page.mouse.click(b.x + 1, b.y + b.height / 2)
  await expect.poll(() => lastEdits(calls).overrides.lantern?.adjust?.saturation).toBeLessThan(-0.9)
  // Yellow without its color is gray.
  await expect.poll(async () => { const c = await colorAt(page); return Math.max(...c) - Math.min(...c) }).toBeLessThan(30)
  assert.ok(Math.max(...before) - Math.min(...before) > 100)
  await panel.getByTestId('production-color-all').click()
  await expect.poll(() => ['arrive', 'stalls'].every(id => lastEdits(calls).overrides[id]?.adjust?.saturation < -0.9)).toBe(true)
  await expect(panel.getByTestId('production-color-all')).toHaveCount(0)
})

test('a picture on top is dragged to its place, sized by a corner and trimmed in time', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { width: 1100 })
  const pip = () => lastEdits(calls)?.overrides.pip || {}
  await page.locator('[data-item="pip"]').click()
  const outline = page.getByTestId('production-layer-outline')
  await expect(outline).toBeVisible()
  const view = await page.getByTestId('production-viewer').boundingBox()
  const at = await outline.boundingBox()
  await page.mouse.move(at.x + at.width / 2, at.y + at.height / 2)
  await page.mouse.down()
  await page.mouse.move(view.x + view.width * 0.6, view.y + view.height * 0.4, { steps: 4 })
  await page.mouse.move(view.x + view.width / 2, view.y + view.height / 2, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => [pip().place?.x, pip().place?.y].map(v => Math.round(v * 100) / 100)).toEqual([0.5, 0.5])

  // The corner across from the one that is pulled stays where it is.
  await expect.poll(async () => Math.round((await outline.boundingBox()).x + (await outline.boundingBox()).width / 2 - view.x - view.width / 2)).toBeLessThan(2)
  const before = await outline.boundingBox()
  const corner = await page.locator('[data-corner="bottom-right"]').boundingBox()
  await page.mouse.move(corner.x + corner.width / 2, corner.y + corner.height / 2)
  await page.mouse.down()
  await page.mouse.move(corner.x + corner.width / 2 + 60, corner.y + corner.height / 2 + 5, { steps: 6 })
  await page.mouse.up()
  await expect.poll(() => pip().place?.w).toBeGreaterThan(0.3)
  const after = await outline.boundingBox()
  assert.ok(Math.abs(after.x - before.x) < 2 && Math.abs(after.y - before.y) < 2, JSON.stringify([before, after]))

  await dragBy(page, page.locator('[data-edge-of="pip"][data-edge="start"]'), 40)
  await expect.poll(() => pip().from_delta).toBeGreaterThan(0.1)
  await page.getByRole('button', { name: 'Whole frame', exact: true }).click()
  await expect.poll(() => pip().place).toEqual({ full: true })
})

test('tools are in reach: trims in the bar, a track muted at its glyph, volume on the sound itself', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { width: 1100 })
  const bar = page.getByTestId('production-toolbar')
  await page.locator('[data-item="arrive"]').click()
  await expect(bar.locator('[data-tool="trim-end"]')).toBeDisabled()
  await seekTo(page, 2.5)
  await bar.locator('[data-tool="trim-end"]').click()
  await expect.poll(() => lastEdits(calls).overrides.arrive?.out_delta).toBeLessThan(-0.5)

  const shots = page.locator('[data-mute="main"]')
  await shots.click()
  await expect.poll(() => ['arrive', 'stalls'].every(id => lastEdits(calls).overrides[id]?.mute === true)).toBe(true)
  await expect(shots).toHaveAttribute('aria-pressed', 'true')
  await shots.click()
  await expect.poll(() => ['arrive', 'stalls'].some(id => lastEdits(calls).overrides[id]?.mute === true)).toBe(false)
  // One that was silent by itself stays so.
  await openTab(page, 'sound')
  await page.getByTestId('production-sound').getByRole('switch', { name: 'Mute' }).click()
  await shots.click()
  await expect.poll(() => lastEdits(calls).overrides.stalls?.mute).toBe(true)
  await shots.click()
  await expect.poll(() => [lastEdits(calls).overrides.arrive?.mute, !!lastEdits(calls).overrides.stalls?.mute]).toEqual([true, false])

  await page.locator('[data-item="music"]').click()
  const line = await page.locator('[data-volume-line]').boundingBox()
  await page.mouse.move(line.x + line.width / 2, line.y + line.height / 2)
  await page.mouse.down()
  await page.mouse.move(line.x + line.width / 2, line.y + line.height / 2 + 6, { steps: 4 })
  await page.mouse.up()
  await expect.poll(() => lastEdits(calls).overrides.music?.gain_db).toBeLessThan(-4)
  // A sound has no picture: its panel says what it has.
  await expect(page.getByTestId('production-tabs').locator('[role="radio"]')).toHaveCount(2)
})

test('every tool under the strip is in reach, whatever is selected and however wide the editor is', { timeout: 120000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  for (const touch of [true, false]) {
    const { page } = await boot(t, { width: 750, height: 750, touch, panel: false })
    for (const item of ['title', 'arrive', 'title-card']) {
      await page.locator(`[data-item="${item}"]`).click()
      for (const width of [360, 400, 455, 470, 498, 502, 520, 600, 630, 645, 700, 750, 800, 900, 925, 960, 1005, 1100]) {
        await page.setViewportSize({ width: width + 40, height: 790 })
        await page.evaluate(width => { window.stage.width.value = width }, width)
        const over = () => page.getByTestId('production-toolbar').evaluate((bar, width) => {
          const all = [...bar.querySelectorAll('button')].map(b => b.getBoundingClientRect()).sort((a, b) => a.left - b.left)
          // Past the edge, or under the one before it.
          return all.some((r, i) => r.right > width + 0.5 || r.left < 0 || (i && r.left < all[i - 1].right - 1))
        }, width)
        await expect.poll(over, { message: `${touch ? 'touch' : 'mouse'}, ${item}, ${width} wide`, timeout: 1500 }).toBe(false)
      }
      await expect(page.getByTestId('production-fit')).toBeVisible()
    }
  }
})

/** What a saved version says its title is, by the media its file has. */
const titleIn = (versions, media) => versions[media]?.overrides?.title?.text
async function typeWords(page, words) {
  await page.getByTestId('production-words').first().click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type(words)
}
/** The media whose files are asked for from now on. */
function filesAsked(page) {
  const files = []
  page.on('request', r => { const m = r.url().match(/\/media\/(\d+)\/file/); if (m && Number(m[1]) > 100) files.push(Number(m[1])) })
  return files
}

test('words are in the file and the saved version the moment they are typed', { timeout: 120000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  const files = filesAsked(page)
  await page.locator('[data-item="title"]').click()
  // Download, right after the last key: the file is a version with those words.
  await typeWords(page, 'Final cut')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await expect.poll(() => files.at(-1)).toBeGreaterThan(100)
  assert.equal(titleIn(versions, files.at(-1)), 'Final cut')
  // Save version.
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Kept')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(2)
  assert.equal(titleIn(versions, 102), 'Kept')
  // Another look, then Done: both, in one version, and nothing is left over.
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Doors open')
  await page.locator('[data-look="neon"]').click()
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  assert.equal(calls.revisions.length, 3)
  assert.deepEqual([titleIn(versions, 103), versions[103].overrides.title.look], ['Doors open', 'neon'])
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  // Words alone, then Done.
  await page.getByTestId('production-edit').click()
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Last call')
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  assert.equal(titleIn(versions, 104), 'Last call')
})

test('a file is what was on screen when it was asked for, also while a version is being saved', { timeout: 120000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  const files = filesAsked(page)
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'First')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await typeWords(page, 'Second')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  // Typed after it was asked for: the next version's, not this file's.
  await typeWords(page, 'Third')
  rendered()
  await expect.poll(() => files.at(-1)).toBe(102)
  assert.deepEqual([titleIn(versions, 101), titleIn(versions, 102)], ['First', 'Second'])
  await expect(page.getByTestId('production-words').first()).toHaveValue('Third')
  await expect(page.getByTestId('production-save')).toBeVisible()
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  assert.equal(titleIn(versions, 103), 'Third')
})

test('changed and saved before the last version is in view: it goes over that version', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  await page.evaluate(() => { window.stage.showAfter.value = 4000 })
  await page.locator('[data-item="stalls"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Delete')
  await page.getByTestId('production-save').click()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await page.locator('[data-item="lantern"]').click()
  await page.keyboard.press('Delete')
  // The picture has both changes, before that version is in view too.
  await expect(page.locator('[data-item="lantern"]')).toHaveCount(0)
  assert.equal(await page.locator('[data-item="stalls"]').count(), 0)
  await page.getByTestId('production-done').click()
  assert.equal(await page.evaluate(() => window.stage.shown()), 100)
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch', { timeout: 10000 })
  assert.deepEqual(calls.saves, [100, 101])
  assert.deepEqual([versions[102].overrides.stalls?.hidden, versions[102].overrides.lantern?.hidden], [true, true])
})

test('the picture never has a new look on old words', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="title"]').click()
  await seekTo(page, 0.7)
  // Every picture of the words that is shown, as [words, size].
  await page.evaluate(() => {
    window.shown = []
    window.empty = 0
    const look = () => {
      window.empty += [...document.querySelectorAll('[data-testid="production-viewer"] img:not([src])')].filter(i => Number(getComputedStyle(i.parentElement).opacity) > 0).length
      const img = [...document.querySelectorAll('[data-testid="production-viewer"] img')].filter(i => i.src.includes('/productions/frame/') && Number(getComputedStyle(i.parentElement).opacity) > 0).map(i => i.src.match(/frame\/([0-9a-f]{32})/)[1])
      for (const key of img) if (!window.shown.includes(key)) window.shown.push(key)
      requestAnimationFrame(look)
    }
    look()
  })
  const pairs = async () => (await page.evaluate(() => window.shown)).map(k => FRAMES.get(k)).map(([words, px]) => [words, Math.round(px)]).filter(([w]) => w !== 'Every stall')
  await expect.poll(pairs).toEqual([['Night market', 22]])
  // New pictures take their time, as they do when they are drawn first.
  await page.route('**/api/productions/frame/*.png*', async route => { await new Promise(resolve => setTimeout(resolve, 150)); return route.fallback() })
  // Words, then at once another size; the other way about, with the answer to the size still on its way.
  await typeWords(page, 'Daybreak')
  const larger = async () => dragBy(page, page.locator('[data-grip="bottom-right"]'), 24, 14)
  await expect(page.getByTestId('production-panel').getByRole('slider', { name: 'Size' })).toHaveCount(0)
  await larger()
  await expect.poll(async () => (await pairs()).at(-1)[0]).toBe('Daybreak')
  await page.waitForTimeout(200)
  let all = await pairs()
  const grown = all.at(-1)[1]
  assert.ok(grown > 22 && !all.some(([w, px]) => w === 'Night market' && px !== 22), JSON.stringify(all))
  calls.delay = 500
  await larger()
  await page.waitForTimeout(100)
  await typeWords(page, 'Nightfall')
  await expect.poll(async () => (await pairs()).at(-1)[0], { timeout: 6000 }).toBe('Nightfall')
  all = await pairs()
  assert.ok(!all.some(([w, px]) => w === 'Daybreak' && px !== grown), JSON.stringify(all))
  // Nor an empty box where words are on their way.
  assert.equal(await page.evaluate(() => window.empty), 0)
  // What is typed while an answer is on its way stays in the field.
  await typeWords(page, 'One two')
  await page.waitForTimeout(450)
  await page.keyboard.type(' three four')
  await page.waitForTimeout(1500)
  await expect(page.getByTestId('production-words').first()).toHaveValue('One two three four')
  await expect.poll(async () => (await pairs()).at(-1)[0]).toBe('One two three four')
})

test('what is changed while a new video is saved goes along to it, steps back and all', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  await page.evaluate(() => { window.stage.showAfter.value = 1200 })
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'First')
  await page.getByTestId('production-save-more').click()
  await page.getByText('Save as a new video').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await typeWords(page, 'Second')
  rendered()
  // And after the answer, before the new video is in view.
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await page.locator('[data-item="stalls"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Delete')
  await expect.poll(() => page.evaluate(() => window.stage.shown())).toBe(101)
  await expect.poll(() => [calls.assetDrafts[2]?.overrides?.title?.text, calls.assetDrafts[2]?.overrides?.stalls?.hidden]).toEqual(['Second', true])
  await page.getByTestId('production-undo').click()
  await expect(page.locator('[data-item="stalls"]')).toBeVisible()
  // The original has none of it: nothing was put into its draft after it was saved.
  assert.equal(calls.assetDrafts[1]?.overrides?.stalls, undefined)
  await page.getByTestId('production-done').click()
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  assert.deepEqual(calls.saves, [100, 101])
  assert.equal(titleIn(versions, 102), 'Second')
})

const SENTENCE = 'The glow of the morning sun over the ocean'
for (const latency of [0, 440]) {
  test(`typing goes on through a save, with ${latency} ms to the server`, { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
    const { page, calls } = await boot(t, { height: 820 })
    await seekTo(page, 0.6)
    await page.locator('[data-item="title"]').click()
    await page.getByTestId('production-keyframes').click()
    const time = await page.getByTestId('production-time').innerText()
    const long = async () => (await page.locator('[data-item="title"]').boundingBox()).width
    await typeWords(page, 'Before')
    await page.waitForTimeout(500)
    const width = await long()
    calls.delay = latency
    calls.rendering = new Promise(resolve => setTimeout(resolve, 300 + latency))
    await page.evaluate(ms => { window.stage.showAfter.value = 80 + ms }, latency)
    const field = page.getByTestId('production-words').first()
    // The very field, not one like it.
    await field.evaluate(el => { el.dataset.mine = 'yes' })
    await page.getByTestId('production-save').click()
    await field.click()
    await page.keyboard.press('Control+a')
    await page.keyboard.type(SENTENCE, { delay: 57 })
    assert.equal(await page.evaluate(() => window.stage.shown()), 101, 'the new version came into view meanwhile')
    await expect(field).toHaveValue(SENTENCE)
    assert.deepEqual(await page.evaluate(() => [document.activeElement.dataset.mine, document.activeElement.selectionStart]), ['yes', SENTENCE.length])
    await expect.poll(() => calls.assetDrafts[1]?.overrides?.title, { timeout: 8000 }).toEqual({ text: SENTENCE })
    await expect(page.getByTestId('production-dope-sheet')).toBeVisible()
    await expect(page.getByTestId('production-panel')).toBeVisible()
    await expect(page.locator('[data-item="title"]')).toHaveAttribute('aria-pressed', 'true')
    assert.equal(await page.getByTestId('production-time').innerText(), time)
    assert.ok(Math.abs(await long() - width) < 1)
    // One step back is this side of the save: the words saved.
    await page.getByTestId('production-undo').click()
    await expect(field).toHaveValue('Before')
  })
}

test('a version that is in view before the answer to its save is gone on with', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Before')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  const field = page.getByTestId('production-words').first()
  await field.click()
  await page.keyboard.press('End')
  await page.keyboard.type(' and')
  await page.evaluate(() => window.stage.show(2, 101))
  await page.keyboard.type(' after')
  rendered()
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await page.keyboard.type(' it')
  await expect(field).toHaveValue('Before and after it')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.saves).toEqual([100, 101])
  assert.equal(titleIn(versions, 102), 'Before and after it')
})

test('letters typed into a field that went are no shortcuts', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="title"]').click()
  await seekTo(page, 0.7)
  await page.getByTestId('production-words').first().click()
  // The chat builds the panel anew, as it does across a width.
  await page.evaluate(() => window.stage.remount())
  await expect(page.getByTestId('production-stage')).toBeVisible()
  await page.getByTestId('production-stage').hover()
  const n = calls.timeline.length
  await page.keyboard.type('swq')
  await page.waitForTimeout(400)
  assert.ok(calls.timeline.slice(n).every(e => !Object.keys(e.overrides || {}).length && !Object.keys(e.added || {}).length))
})

test('a download behind a save waits for nothing but the saves', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  const files = filesAsked(page)
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  // The chat is slow to show what was saved.
  await page.evaluate(() => { window.stage.showAfter.value = 20_000 })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'First')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await typeWords(page, 'Second')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  rendered()
  await expect.poll(() => files.at(-1), { timeout: 3000 }).toBe(102)
  assert.deepEqual([titleIn(versions, 102), calls.saves], ['Second', [100, 101]])
  // One that cannot be saved ends, and what was changed is still there.
  let refused = 0
  await page.route('**/revision', route => { refused++; return route.fulfill({ status: 500, json: { detail: 'No room' } }) })
  await typeWords(page, 'Third')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await expect.poll(() => refused).toBe(1)
  await page.waitForTimeout(500)
  assert.equal(refused, 1)
  await expect(page.getByTestId('production-words').first()).toHaveValue('Third')
  await expect(page.getByTestId('production-save')).toBeEnabled()
  assert.equal(files.at(-1), 102)
})

test('what did not get through is sent again by itself', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  await page.locator('[data-item="title"]').click()
  const problem = page.getByTestId('production-stage').getByRole('alert')
  // Back with a word from the browser.
  calls.offline = true
  await typeWords(page, 'No signal')
  await page.getByTestId('production-save').click()
  await expect(problem).toBeVisible()
  calls.offline = false
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(problem).toHaveCount(0)
  await expect.poll(() => calls.draftPuts.at(-1)?.overrides?.title?.text).toBe('No signal')
  await expect.poll(() => calls.timeline.at(-1).overrides.title?.text).toBe('No signal')
  // And without one: now and then it is tried.
  calls.offline = true
  await typeWords(page, 'Recovered')
  await expect(problem).toBeVisible()
  await page.waitForTimeout(700)
  calls.offline = false
  await expect.poll(() => calls.draftPuts.at(-1)?.overrides?.title?.text, { timeout: 9000 }).toBe('Recovered')
  await expect(problem).toHaveCount(0)
  await expect.poll(() => calls.timeline.at(-1).overrides.title?.text).toBe('Recovered')
})

test('a file goes out under the name just typed', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page } = await boot(t)
  await page.route('**/media/100/file*', route => route.fulfill({ contentType: 'video/mp4', body: 'x' }))
  await page.getByTestId('production-title').click()
  await page.keyboard.type('Last light')
  const file = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  assert.equal((await file).suggestedFilename(), 'Last light.mp4')
})

test('another version picked while one is being saved is not taken for it', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  versions[150] = { overrides: { stalls: { hidden: true } }, takes: {}, params: {} }
  await page.evaluate(() => window.stage.know(2, 150))
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Over the first')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await page.evaluate(() => window.stage.pick(150))
  // That version, only watched for now, and nothing of what is being saved in it.
  await expect(page.getByTestId('production-edit')).toHaveText('Saving…')
  await expect(page.getByTestId('production-edit')).toBeDisabled()
  rendered()
  await expect(page.locator('[data-item="title"]')).toContainText('Title')
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await page.locator('[data-item="title"]').click()
  await expect(page.getByTestId('production-words').first()).toHaveValue('Night market')
  await typeWords(page, 'Over the second')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.saves).toEqual([100, 150])
  assert.deepEqual(calls.revisions.map(r => r.edits.overrides), [{ title: { text: 'Over the first' } }, { title: { text: 'Over the second' } }])
  assert.deepEqual([titleIn(versions, 101), titleIn(versions, 102), versions[102].overrides.stalls.hidden], ['Over the first', 'Over the second', true])
})

test('a stored draft that could not be read is not written over', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const draft = { overrides: { stalls: { hidden: true }, title: { text: 'From before', size: 1.5 } }, takes: {}, params: {} }
  const { page, calls } = await boot(t, { draft, unread: true })
  await expect(page.getByTestId('production-stage').getByRole('alert')).toBeVisible()
  await page.locator('[data-item="lantern"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Delete')
  await expect(page.locator('[data-item="lantern"]')).toHaveCount(0)
  // Saving would let go of it as well.
  await page.getByTestId('production-save').click()
  await page.waitForTimeout(1200)
  assert.deepEqual([calls.draftPuts.length, calls.draftDeletes, calls.revisions.length], [0, 0, 0])
  // Built again meanwhile, it still knows that it has not seen it.
  await page.evaluate(() => window.stage.remount())
  await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  await page.waitForTimeout(700)
  assert.deepEqual([calls.draftPuts.length, calls.draftDeletes], [0, 0])
  // Read by itself in the end: what was stored, with what was changed meanwhile over it.
  calls.unread = false
  await expect.poll(() => calls.draftPuts.at(-1), { timeout: 20000 }).toEqual({ overrides: { ...draft.overrides, lantern: { hidden: true } }, takes: {}, params: {} })
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await expect(page.locator('[data-item="lantern"]')).toHaveCount(0)
  await expect(page.getByTestId('production-stage').getByRole('alert')).toHaveCount(0)
})

test('somebody else\'s version that comes while one is being saved has an editor of its own', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  versions[150] = { overrides: { stalls: { hidden: true } }, takes: {}, params: {} }
  await page.evaluate(() => { window.stage.showAfter.value = 30_000 })
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'Mine')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  // Nobody knew of it: it might be the one being saved, until the answer says it is not.
  await page.evaluate(() => window.stage.show(9, 150))
  await expect(page.locator('[data-item="stalls"]')).toBeVisible()
  rendered()
  await expect(page.locator('[data-item="stalls"]')).toHaveCount(0)
  await page.locator('[data-item="title"]').click()
  await expect(page.getByTestId('production-words').first()).toHaveValue('Night market')
  await typeWords(page, 'Theirs')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.saves).toEqual([100, 150])
})

test('a download goes on over its own version when another is opened, and takes nobody\'s draft', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls, versions } = await boot(t)
  const files = filesAsked(page)
  versions[150] = { overrides: {}, takes: {}, params: {} }
  await page.evaluate(() => window.stage.know(2, 150))
  let rendered
  calls.rendering = new Promise(resolve => { rendered = resolve })
  await page.locator('[data-item="title"]').click()
  await typeWords(page, 'First')
  await page.getByTestId('production-save').click()
  await expect.poll(() => calls.revisions.length).toBe(1)
  await typeWords(page, 'Second')
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await page.evaluate(() => window.stage.pick(150))
  await expect(page.getByTestId('production-edit')).toHaveText('Saving…')
  rendered()
  await expect.poll(() => files.at(-1)).toBe(102)
  assert.deepEqual([calls.saves, titleIn(versions, 102)], [[100, 101], 'Second'])
  assert.match(calls.revisions[0].draft, /^writing/)
  assert.equal(calls.revisions[1].draft, null)
})

test('what cannot be asked for as it is now is not copied as it was', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t, { panel: false })
  const failed = () => page.evaluate(() => window.stage.toasts().filter(m => m.startsWith("Couldn't copy")).length)
  await page.locator('[data-item="music"]').click()
  calls.offline = true
  await dragBy(page, page.locator('[data-edge-of="music"][data-edge="end"]'), -50)
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+d')
  await expect.poll(failed).toBe(1)
  // Later as well, as long as the picture is from before.
  await expect(page.getByTestId('production-stage').getByRole('alert')).toBeVisible()
  await expect.poll(failed, { timeout: 10000 }).toBe(0)
  await page.keyboard.press('Control+c')
  await expect.poll(failed).toBe(1)
  await page.keyboard.press('Control+v')
  calls.offline = false
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(page.getByTestId('production-stage').getByRole('alert')).toHaveCount(0)
  await page.keyboard.press('Control+v')
  await page.waitForTimeout(400)
  assert.ok(calls.timeline.every(e => !Object.keys(e.added || {}).length))
  // Then it is.
  await page.keyboard.press('Control+d')
  await expect.poll(() => Object.keys(lastEdits(calls).added || {}).length).toBe(1)
})

test('an answer for an editor that is gone changes nothing', { timeout: 60000, skip: !hasFfmpeg && 'ffmpeg is not installed' }, async t => {
  const { page, calls } = await boot(t)
  let answer
  const asked = new Promise(resolve => { answer = resolve })
  await page.route('**/loudness*', async route => { await asked; return route.fulfill({ json: { levels: { 11: -10, 12: -10, 13: -10, 14: -10 } } }) })
  await openTab(page, 'video')
  await page.getByTestId('production-even-sound').click()
  await page.evaluate(() => window.stage.remount())
  await expect(page.locator('[data-item="arrive"]')).toBeVisible()
  const n = calls.timeline.length
  answer()
  await page.waitForTimeout(900)
  assert.ok(calls.timeline.slice(n).every(e => !Object.keys(e.overrides || {}).length))
  assert.equal(calls.draftPuts.length, 0)
})
