// Plays a timeline document live from its takes. Nothing is rendered to a
// file: pictures are ordinary <video> and <img> elements placed and cropped
// with CSS, transitions are opacity and clipping, text is the server's own
// picture of it, and sound is scheduled on the Web Audio clock, which is also
// the master clock while playing (the page clock stands in when the browser
// will not start audio). A clip that is slow to load shows its poster; the
// clock never waits for it.
import type { AudioItem, CardItem, TextItem, Timeline, TimelineItem, VisualItem } from './types'
import { clamp, dbToGain, gainAt, gainPoints, rowsOf, sourceTime, transitionOf } from './timeline'

export interface PlayerSources {
  /** The take's original file (Range-capable). */
  file(mediaId: number): string
  /** A still picture of the take, shown until its video has a frame. */
  poster(mediaId: number): string
  /** The server's picture of a text item. */
  text(key: string): string
}

interface Layer {
  key: string
  el: HTMLDivElement
  box: HTMLDivElement | null
  media: HTMLVideoElement | HTMLImageElement | null
  poster: HTMLImageElement | null
  sig: string
}

interface Placed { item: VisualItem | CardItem; z: number; main: boolean }

const pct = (v: number) => `${v * 100}%`
const FULL = { x: 0, y: 0, w: 1, h: 1 }

export class Player {
  private stage: HTMLElement
  private sources: PlayerSources
  private onTime: (t: number) => void
  private onState: (playing: boolean) => void
  private doc: Timeline | null = null
  private visual: Placed[] = []
  private texts: TextItem[] = []
  private audio: AudioItem[] = []
  private byId: Record<string, TimelineItem> = {}
  private layers = new Map<string, Layer>()
  private buffers = new Map<number, Promise<AudioBuffer | null>>()
  private voices: Array<{ src: AudioBufferSourceNode; gain: GainNode }> = []
  private gen = 0
  private ctx: AudioContext | null
  private master: GainNode | null
  private layerRoot: HTMLDivElement
  private dipEl: HTMLDivElement
  private textRoot: HTMLDivElement
  private raf = 0
  private destroyed = false
  private useCtx = false
  private t = 0
  private t0 = 0
  private c0 = 0
  private _muted = false
  playing = false

  constructor(stage: HTMLElement, sources: PlayerSources, handlers: { onTime?: (t: number) => void; onState?: (playing: boolean) => void } = {}) {
    this.stage = stage
    this.sources = sources
    this.onTime = handlers.onTime || (() => {})
    this.onState = handlers.onState || (() => {})
    const AC = (window as any).AudioContext || (window as any).webkitAudioContext
    this.ctx = AC ? new AC() : null
    this.master = this.ctx ? this.ctx.createGain() : null
    if (this.ctx && this.master) this.master.connect(this.ctx.destination)
    // Its own stacking context: the layers' z-order never reaches the app's.
    Object.assign(stage.style, { position: 'relative', overflow: 'hidden', isolation: 'isolate' })
    this.layerRoot = this.div('position:absolute;inset:0')
    this.dipEl = this.div('position:absolute;inset:0;opacity:0;pointer-events:none;z-index:2000')
    this.textRoot = this.div('position:absolute;inset:0;pointer-events:none;z-index:3000')
    stage.append(this.layerRoot, this.dipEl, this.textRoot)
    this.raf = requestAnimationFrame(() => this.tick())
  }

  private div(css: string) {
    const d = document.createElement('div')
    d.style.cssText = css
    return d
  }

  /** Let go of every element, decoder and sound. The player is unusable after. */
  destroy() {
    if (this.destroyed) return
    this.destroyed = true
    cancelAnimationFrame(this.raf)
    this.stopVoices()
    for (const key of [...this.layers.keys()]) this.dropLayer(key)
    this.layerRoot.remove()
    this.dipEl.remove()
    this.textRoot.remove()
    this.buffers.clear()
    void this.ctx?.close().catch(() => {})
    this.ctx = null
    this.master = null
  }

  // ---- document ------------------------------------------------------------------------

  setTimeline(doc: Timeline) {
    this.doc = doc
    this.stage.style.background = doc.background || '#000'
    const rows = rowsOf(doc)
    this.visual = [
      ...rows.main.map((item, i) => ({ item, z: 1 + i, main: true })),
      ...rows.overlay.map((item, i) => ({ item, z: 1000 + i, main: false })),
    ]
    this.texts = rows.text.filter((t): t is TextItem => t.kind === 'text')
    this.audio = rows.audio
    this.byId = Object.fromEntries(rows.main.concat(rows.overlay as any).map(it => [it.id, it]))
    for (const a of this.audio) void this.buffer(a.media_id)
    this.t = Math.min(this.t, doc.duration)
    if (this.playing) {
      // Keep the clock where it is; only the sound needs placing again.
      const now = this.time
      this.t0 = Math.min(now, doc.duration)
      this.c0 = this.clockNow()
      this.schedule()
    }
  }

  get duration() { return this.doc?.duration || 0 }

  // ---- transport -----------------------------------------------------------------------

  private clockNow() {
    return this.useCtx && this.ctx ? this.ctx.currentTime : performance.now() / 1000
  }

  get time(): number {
    if (!this.playing) return this.t
    return this.t0 + (this.clockNow() - this.c0)
  }

  async play() {
    if (this.playing || !this.doc || this.destroyed) return
    if (this.t >= this.doc.duration - 0.03) this.t = 0
    // A browser that will not start audio gets the page clock instead; never wait long for it.
    if (this.ctx) await Promise.race([this.ctx.resume().catch(() => {}), new Promise(r => setTimeout(r, 300))])
    if (this.destroyed || this.playing) return
    this.useCtx = this.ctx?.state === 'running'
    this.t0 = this.t
    this.c0 = this.clockNow()
    this.playing = true
    this.schedule()
    this.onState(true)
  }

  pause() {
    if (!this.playing) return
    this.t = clamp(this.time, 0, this.duration)
    this.playing = false
    this.stopVoices()
    this.onState(false)
  }

  toggle() {
    if (this.playing) this.pause()
    else void this.play()
  }

  seek(t: number) {
    const tt = clamp(t, 0, this.duration)
    if (this.playing) {
      this.t0 = tt
      this.c0 = this.clockNow()
      this.schedule()
    } else {
      this.t = tt
    }
  }

  get muted() { return this._muted }
  set muted(value: boolean) {
    this._muted = value
    if (this.master) this.master.gain.value = value ? 0 : 1
  }

  // ---- sound ---------------------------------------------------------------------------

  private buffer(mediaId: number) {
    let p = this.buffers.get(mediaId)
    if (!p) {
      const ctx = this.ctx
      p = ctx
        ? fetch(this.sources.file(mediaId))
          .then(r => (r.ok ? r.arrayBuffer() : Promise.reject(new Error(String(r.status)))))
          .then(b => ctx.decodeAudioData(b))
          .catch(() => null)
        : Promise.resolve(null)
      this.buffers.set(mediaId, p)
    }
    return p
  }

  private stopVoices() {
    for (const v of this.voices) {
      try { v.src.stop() } catch { /* already stopped */ }
      v.gain.disconnect()
    }
    this.voices = []
    this.gen++
  }

  private async schedule() {
    this.stopVoices()
    if (!this.useCtx || !this.ctx || !this.master) return
    const gen = this.gen
    for (const a of this.audio) {
      const end = a.start + a.duration
      if (this.time >= end - 0.02) continue
      const buf = await this.buffer(a.media_id)
      if (gen !== this.gen || !this.playing || !this.ctx || !this.master) return
      if (!buf) continue
      const now = this.time
      const from = Math.max(now, a.start)
      if (from >= end) continue
      const at = this.ctx.currentTime + (from - now)
      const src = this.ctx.createBufferSource()
      const gain = this.ctx.createGain()
      src.buffer = buf
      src.connect(gain)
      gain.connect(this.master)
      gain.gain.setValueAtTime(gainAt(a, from), at)
      for (const p of gainPoints(a, from)) gain.gain.linearRampToValueAtTime(gainAt(a, p), at + (p - from))
      const offset = a.src_in + (from - a.start)
      if (offset < buf.duration) src.start(at, offset, end - from)
      this.voices.push({ src, gain })
    }
  }

  // ---- pictures ------------------------------------------------------------------------

  private layerFor(p: Placed): Layer {
    const it = p.item
    const key = it.kind === 'card' ? `${it.track}|${it.id}|card` : `${it.track}|${it.id}|${it.media_id}`
    let L = this.layers.get(key)
    if (!L) {
      const el = this.div('position:absolute;inset:0')
      let box: HTMLDivElement | null = null
      let media: HTMLVideoElement | HTMLImageElement | null = null
      let poster: HTMLImageElement | null = null
      if (it.kind !== 'card') {
        box = this.div('position:absolute;overflow:hidden')
        poster = document.createElement('img')
        poster.decoding = 'async'
        poster.draggable = false
        poster.alt = ''
        poster.src = this.sources.poster(it.media_id)
        poster.style.cssText = 'position:absolute;display:block;max-width:none'
        box.append(poster)
        if (it.kind === 'clip') {
          const v = document.createElement('video')
          v.muted = true
          v.playsInline = true
          v.preload = 'auto'
          v.src = this.sources.file(it.media_id)
          v.style.cssText = 'position:absolute;display:block;max-width:none;opacity:0'
          // The first frame paints over the poster; until then the poster shows.
          v.addEventListener('loadeddata', () => { v.style.opacity = '1' })
          try { v.currentTime = it.src_in } catch { /* before metadata */ }
          media = v
        } else {
          const img = document.createElement('img')
          img.decoding = 'async'
          img.draggable = false
          img.alt = ''
          img.style.cssText = 'position:absolute;display:block;max-width:none'
          img.src = this.sources.file(it.media_id)
          media = img
        }
        box.append(media)
        el.append(box)
      }
      this.layerRoot.append(el)
      L = { key, el, box, media, poster, sig: '' }
      this.layers.set(key, L)
    }
    const doc = this.doc!
    const sig = JSON.stringify([it.kind === 'card' ? it.color : [it.box, it.crop, it.opacity], p.z, p.main, doc.width, doc.height])
    if (sig !== L.sig) {
      L.sig = sig
      L.el.style.zIndex = String(p.z)
      if (it.kind === 'card') {
        L.el.style.background = it.color || '#000'
      } else {
        // A main-track picture owns the frame: a dissolve into it covers what was there.
        L.el.style.background = p.main ? (doc.background || '#000') : 'transparent'
        const b = it.box || { x: 0, y: 0, w: doc.width, h: doc.height }
        const c = it.crop || FULL
        Object.assign(L.box!.style, { left: pct(b.x / doc.width), top: pct(b.y / doc.height), width: pct(b.w / doc.width), height: pct(b.h / doc.height) })
        const place = { width: pct(1 / c.w), height: pct(1 / c.h), left: pct(-c.x / c.w), top: pct(-c.y / c.h) }
        Object.assign(L.media!.style, place)
        Object.assign(L.poster!.style, place)
      }
    }
    return L
  }

  private textLayer(it: TextItem): Layer | null {
    if (!it.image?.key) return null
    const key = `text|${it.id}|${it.image.key}`
    let L = this.layers.get(key)
    if (!L) {
      const el = this.div('position:absolute;inset:0;opacity:0')
      const img = document.createElement('img')
      img.decoding = 'async'
      img.draggable = false
      img.alt = ''
      img.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block'
      img.src = this.sources.text(it.image.key)
      el.append(img)
      this.textRoot.append(el)
      L = { key, el, box: null, media: img, poster: null, sig: '' }
      this.layers.set(key, L)
    }
    return L
  }

  private dropLayer(key: string) {
    const L = this.layers.get(key)
    if (!L) return
    if (L.media instanceof HTMLVideoElement) {
      // Release the decoder and the network request, not just the node.
      L.media.pause()
      L.media.removeAttribute('src')
      L.media.load()
    }
    L.el.remove()
    this.layers.delete(key)
  }

  private fx(it: VisualItem | CardItem, t: number) {
    const main = (it.kind !== 'card' && it.follows ? this.byId[it.follows] : null) || it
    const tr = transitionOf(main)
    const p = tr.duration > 0 ? clamp((t - main.start) / tr.duration, 0, 1) : 1
    if (tr.kind === 'dissolve') return { opacity: p, clip: 'none' }
    if (tr.kind === 'wipe') return { opacity: 1, clip: `inset(0 ${((1 - p) * 100).toFixed(3)}% 0 0)` }
    return { opacity: 1, clip: 'none' }
  }

  private tick() {
    if (this.destroyed) return
    this.raf = requestAnimationFrame(() => this.tick())
    const doc = this.doc
    if (!doc) return
    let t = this.time
    if (this.playing && t >= doc.duration) {
      this.pause()
      this.t = doc.duration
      t = doc.duration
    }
    this.onTime(t)
    // At the very end, keep showing the last frame.
    const tv = Math.min(t, Math.max(0, doc.duration - 1e-3))
    const lead = this.playing ? 2.5 : 0.6

    const want = new Set<string>()
    for (const p of this.visual) {
      const it = p.item
      const end = it.start + it.duration
      if (tv < it.start - lead || tv >= end) continue
      const L = this.layerFor(p)
      want.add(L.key)
      if (tv < it.start) {
        // Loading ahead: hidden, parked on its first frame.
        L.el.style.opacity = '0'
        L.el.style.zIndex = '-1'
        L.sig = ''
        if (L.media instanceof HTMLVideoElement && it.kind === 'clip') {
          if (!L.media.paused) L.media.pause()
          L.media.muted = true
          if (!L.media.seeking && L.media.readyState >= 1 && Math.abs(L.media.currentTime - it.src_in) > 0.05) L.media.currentTime = it.src_in
        }
        continue
      }
      const fx = this.fx(it, tv)
      const opacity = fx.opacity * (it.kind !== 'card' && it.opacity != null ? it.opacity : 1)
      L.el.style.opacity = String(opacity)
      L.el.style.clipPath = fx.clip
      if (it.kind === 'clip' && L.media instanceof HTMLVideoElement) this.sync(L.media, it, tv, fx.opacity)
    }

    for (const it of this.texts) {
      if (tv < it.start - lead || tv >= it.start + it.duration) continue
      const L = this.textLayer(it)
      if (!L) continue
      want.add(L.key)
      L.el.style.opacity = tv >= it.start ? '1' : '0'
    }

    for (const key of [...this.layers.keys()]) if (!want.has(key)) this.dropLayer(key)

    // Dip to a color at the tail of a main-track item.
    let dip = 0
    let dipColor = '#000'
    for (const { item: it } of this.visual) {
      const out = it.out
      if (!out || out.kind !== 'dip' || !(out.duration > 0)) continue
      const end = it.start + it.duration
      if (tv >= end - out.duration && tv < end) {
        dip = (tv - (end - out.duration)) / out.duration
        dipColor = out.color || '#000'
      }
    }
    this.dipEl.style.opacity = String(dip)
    this.dipEl.style.background = dipColor
  }

  private sync(v: HTMLVideoElement, it: VisualItem, t: number, fade: number) {
    const lt = sourceTime(it, t)
    // A clip's own sound: its volume and mute, silent when it holds a frame.
    const silent = this._muted || !this.playing || it.hold || !!it.mute || it.has_audio === false
    if (v.muted !== silent) v.muted = silent
    if (!silent) {
      const vol = clamp(dbToGain(it.volume_db || 0) * fade, 0, 1)
      if (Math.abs(v.volume - vol) > 0.005) v.volume = vol
    }
    if (this.playing && !it.hold) {
      const rate = clamp(it.speed || 1, 0.1, 8)
      if (v.playbackRate !== rate) v.playbackRate = rate
      if (v.paused) {
        if (!v.seeking && Math.abs(v.currentTime - lt) > 0.05) v.currentTime = lt
        void v.play().catch(() => {})
      } else if (!v.seeking && Math.abs(v.currentTime - lt) > 0.15 * Math.max(1, rate)) {
        v.currentTime = lt
      }
    } else {
      if (!v.paused) v.pause()
      if (!v.seeking && v.readyState >= 1 && Math.abs(v.currentTime - lt) > 0.012) v.currentTime = lt
    }
  }
}
