// Plays a timeline document live from its takes. Nothing is rendered to a
// file: pictures are ordinary <video> and <img> elements placed and cropped
// with CSS, transitions are opacity and clipping, text is the server's own
// picture of it, and sound is scheduled on the Web Audio clock, which is also
// the master clock while playing (the page clock stands in when the browser
// will not start audio). A clip that is slow to load shows its poster, or the
// picture it replaces; the clock never waits for it.
//
// Paused, the picture is the one the rendered file has at that frame: the
// timeline time falls to its frame, and each clip shows the source frame on
// screen at its source time, sought in the middle of that frame.
import type { AudioItem, CardItem, Rect, TextItem, Timeline, TimelineItem, VisualItem } from './types'
import { frameIndex, pickFrame } from './frameFeed'
import { movedAt } from './motion'
import { adjustFilter, clamp, dbToGain, frameFloor, gainAt, gainPoints, layerRect, movedView, rowsOf, seekTarget, sourceTime, takeFps, transitionOf } from './timeline'

export interface PlayerSources {
  /** The take's original file (Range-capable). */
  file(mediaId: number): string
  /** A still picture of the take, shown until its video has a frame. */
  poster(mediaId: number): string
  /** The server's picture of a text item. */
  text(key: string): string
  /** Drawn frames that are decoded and ready to show; null while a frame is not. */
  frames?: { image(key: string): HTMLImageElement | null }
}

interface Layer {
  key: string
  /** The item it shows, whatever take: a new take's layer replaces the old one when ready. */
  owner: string
  el: HTMLDivElement
  area: HTMLDivElement | null
  box: HTMLDivElement | null
  /** The picture inside its box, which moves and is adjusted. */
  pane: HTMLDivElement | null
  media: HTMLVideoElement | HTMLImageElement | null
  poster: HTMLImageElement | null
  ready: boolean
  sig: string
}

interface Placed { item: VisualItem | CardItem; z: number; main: boolean }

const pct = (v: number) => `${v * 100}%`
const FULL = { x: 0, y: 0, w: 1, h: 1 }
const PEAKS_PER_SECOND = 60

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
  /** Each main-track item's successor, whose transition in is its way out. */
  private nextOf: Record<string, VisualItem | CardItem> = {}
  private layers = new Map<string, Layer>()
  private buffers = new Map<number, Promise<AudioBuffer | null>>()
  private peakCache = new Map<number, Promise<Float32Array | null>>()
  private voices: Array<{ src: AudioBufferSourceNode; gain: GainNode }> = []
  private gen = 0
  private ctx: AudioContext | null
  private master: GainNode | null
  private layerRoot: HTMLDivElement
  private dipEl: HTMLDivElement
  private textRoot: HTMLDivElement
  private warmth: SVGSVGElement
  private warmId = `warm-${Math.random().toString(36).slice(2, 8)}`
  private raf = 0
  private destroyed = false
  private useCtx = false
  private t = 0
  private t0 = 0
  private c0 = 0
  private _muted = false
  private _volume = 1
  private preview: { id: string; src: number; until?: number | null } | null = null
  private boxes = new Map<string, Rect>()
  private textShift = new Map<string, [number, number]>()
  playing = false
  loop = false
  /** The stretch that plays again and again, in seconds; null for none. */
  range: [number, number] | null = null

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
    this.warmth = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
    this.warmth.setAttribute('style', 'position:absolute;width:0;height:0')
    stage.append(this.warmth, this.layerRoot, this.dipEl, this.textRoot)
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
    this.warmth.remove()
    this.layerRoot.remove()
    this.dipEl.remove()
    this.textRoot.remove()
    this.buffers.clear()
    this.peakCache.clear()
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
    // Words and graphics: both are the server's pictures over everything.
    this.texts = rows.text.filter(t => t.kind === 'text' || t.kind === 'graphic') as TextItem[]
    this.audio = rows.audio
    this.byId = Object.fromEntries(rows.main.concat(rows.overlay as any).map(it => [it.id, it]))
    this.nextOf = {}
    for (let i = 0; i + 1 < rows.main.length; i++) this.nextOf[rows.main[i].id] = rows.main[i + 1]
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
    if (this.master) this.master.gain.value = value ? 0 : this._volume
  }

  /** How loud the whole video plays, 0 to 1. */
  get volume() { return this._volume }
  set volume(value: number) {
    this._volume = value
    if (this.master) this.master.gain.value = this._muted ? 0 : value
  }

  // ---- editing aids --------------------------------------------------------------------

  /**
   * Show one item alone at one source time (a trim's edge), or go back to
   * the timeline with null.
   */
  setPreview(p: { id: string; src: number; until?: number | null } | null) {
    this.preview = p
  }

  /** Draw an item's picture at another rect while it is dragged; null puts it back. */
  setDragBox(id: string, box: Rect | null) {
    if (box) this.boxes.set(id, box)
    else this.boxes.delete(id)
    for (const L of this.layers.values()) if (L.owner.endsWith(`|${id}`)) L.sig = ''
  }

  /** Move a text item's picture by a fraction of the frame while it is dragged. */
  setTextShift(id: string, shift: [number, number] | null) {
    if (shift) this.textShift.set(id, shift)
    else this.textShift.delete(id)
  }

  /** The loudness outline of a take, `PEAKS_PER_SECOND` values a second, 0..1. */
  peaks(mediaId: number): Promise<Float32Array | null> {
    let p = this.peakCache.get(mediaId)
    if (!p) {
      p = this.buffer(mediaId).then(buf => {
        if (!buf) return null
        const n = Math.max(1, Math.ceil(buf.duration * PEAKS_PER_SECOND))
        const out = new Float32Array(n)
        const per = buf.length / n
        for (let c = 0; c < buf.numberOfChannels; c++) {
          const data = buf.getChannelData(c)
          for (let i = 0; i < n; i++) {
            let m = out[i]
            const end = Math.min(data.length, Math.floor((i + 1) * per))
            for (let j = Math.floor(i * per); j < end; j++) {
              const v = data[j] < 0 ? -data[j] : data[j]
              if (v > m) m = v
            }
            out[i] = m
          }
        }
        return out
      })
      this.peakCache.set(mediaId, p)
    }
    return p
  }

  static readonly PEAKS_PER_SECOND = PEAKS_PER_SECOND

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
      if (a.mute || this.time >= end - 0.02) continue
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
    const owner = `${it.track}|${it.id}`
    const key = it.kind === 'card' ? `${owner}|card` : `${owner}|${it.media_id}`
    let L = this.layers.get(key)
    if (!L) {
      // A new take of an item already on screen: the old picture stays until this one has a frame.
      const replacing = [...this.layers.values()].some(o => o.owner === owner && o.ready)
      const el = this.div('position:absolute;inset:0')
      let area: HTMLDivElement | null = null
      let box: HTMLDivElement | null = null
      let pane: HTMLDivElement | null = null
      let media: HTMLVideoElement | HTMLImageElement | null = null
      let poster: HTMLImageElement | null = null
      const layer: Layer = { key, owner, el, area: null, box: null, pane: null, media: null, poster: null, ready: it.kind === 'card', sig: '' }
      if (it.kind !== 'card') {
        area = this.div('position:absolute;overflow:hidden')
        box = this.div('position:absolute;overflow:hidden')
        pane = this.div('position:absolute;inset:0;transform-origin:0 0')
        box.append(pane)
        if (it.kind === 'clip' && !replacing) {
          poster = document.createElement('img')
          poster.decoding = 'async'
          poster.draggable = false
          poster.alt = ''
          poster.src = this.sources.poster(it.media_id)
          poster.style.cssText = 'position:absolute;display:block;max-width:none;object-fit:fill'
          pane.append(poster)
        }
        if (it.kind === 'clip') {
          const v = document.createElement('video')
          v.muted = true
          v.playsInline = true
          v.preload = 'auto'
          v.src = this.sources.file(it.media_id)
          v.style.cssText = 'position:absolute;display:block;max-width:none;object-fit:fill;opacity:0'
          // The first frame paints over the poster, which then goes for good.
          v.addEventListener('loadeddata', () => {
            v.style.opacity = '1'
            layer.ready = true
            if (layer.poster) { layer.poster.remove(); layer.poster = null }
          })
          try { v.currentTime = it.src_in } catch { /* before metadata */ }
          media = v
        } else {
          const img = document.createElement('img')
          img.decoding = 'async'
          img.draggable = false
          img.alt = ''
          img.style.cssText = 'position:absolute;display:block;max-width:none;object-fit:fill'
          img.addEventListener('load', () => { layer.ready = true })
          img.src = this.sources.file(it.media_id)
          media = img
        }
        pane.append(media)
        area.append(box)
        el.append(area)
      }
      Object.assign(layer, { area, box, pane, media, poster })
      this.layerRoot.append(el)
      L = layer
      this.layers.set(key, L)
    }
    const doc = this.doc!
    const dragBox = this.boxes.get(it.id)
    const sig = JSON.stringify([it.kind === 'card' ? it.color : [dragBox || it.box, it.crop, it.area, it.opacity, it.adjust], p.z, p.main, L.ready, doc.width, doc.height])
    if (sig !== L.sig) {
      L.sig = sig
      L.el.style.zIndex = String(p.z)
      if (it.kind === 'card') {
        L.el.style.background = it.color || '#000'
      } else {
        // A main-track picture owns the frame: a dissolve into it covers what was there.
        // Until it has a frame, what it replaces shows through.
        L.el.style.background = p.main && L.ready ? (doc.background || '#000') : 'transparent'
        const W = doc.width
        const H = doc.height
        // The picture fills its box exactly; the area it was fitted to clips it.
        const rect = p.main ? null : layerRect(it)
        // While it is dragged, the whole picture is placed and the area crops it; a picture on top moves with its area.
        const a = (dragBox && rect ? dragBox : it.area) || { x: 0, y: 0, w: W, h: H }
        const k = dragBox && rect ? dragBox.w / rect.w : 1
        const whole = it.picture || it.box || a
        const b = dragBox && rect ? { x: dragBox.x + (whole.x - rect.x) * k, y: dragBox.y + (whole.y - rect.y) * k, w: whole.w * k, h: whole.h * k } : dragBox || it.box || a
        const c = (dragBox ? it.source_crop : it.crop) || FULL
        Object.assign(L.area!.style, { left: pct(a.x / W), top: pct(a.y / H), width: pct(a.w / W), height: pct(a.h / H) })
        Object.assign(L.box!.style, { left: pct((b.x - a.x) / a.w), top: pct((b.y - a.y) / a.h), width: pct(b.w / a.w), height: pct(b.h / a.h) })
        L.pane!.style.filter = adjustFilter(it.adjust, (r, b) => this.warm(r, b))
        const place = { width: pct(1 / c.w), height: pct(1 / c.h), left: pct(-c.x / c.w), top: pct(-c.y / c.h) }
        Object.assign(L.media!.style, place)
        if (L.poster) Object.assign(L.poster.style, place)
      }
    }
    return L
  }

  /** A filter that warms or cools: CSS has none, so one is drawn up for each strength in use. */
  private warm(red: number, blue: number): string {
    const id = `${this.warmId}-${Math.round(red * 1000)}`
    if (!this.warmth.querySelector(`[id="${id}"]`)) {
      this.warmth.insertAdjacentHTML('beforeend', `<filter id="${id}" color-interpolation-filters="sRGB" x="0" y="0" width="1" height="1"><feColorMatrix type="matrix" values="${red} 0 0 0 0 0 1 0 0 0 0 0 ${blue} 0 0 0 0 0 1 0"/></filter>`)
    }
    return `url(#${id})`
  }

  /** Move over the picture as far as the shot is at `t`; paused, as far as the file is at that frame. */
  private look(L: Layer, it: VisualItem, t: number) {
    const fps = this.doc?.fps || 24
    const frames = Math.max(1, Math.round(it.duration * fps) - 1)
    const view = it.move && it.move.kind !== 'none' ? movedView(it.move, ((t - it.start) * fps) / frames) : null
    let css = ''
    if (view && this.doc) {
      // Within what the frame shows of it, as in the file: a box may reach past the frame.
      const b = it.box || { x: 0, y: 0, w: this.doc.width, h: this.doc.height }
      const seen = (at: number, size: number, frame: number) => { const from = clamp(-at / size, 0, 1); return [from, clamp((frame - at) / size, 0, 1) - from] }
      const [x0, w] = seen(b.x, b.w, this.doc.width)
      const [y0, h] = seen(b.y, b.h, this.doc.height)
      css = `translate(${pct(x0 - view.zoom * (x0 + view.x * w))}, ${pct(y0 - view.zoom * (y0 + view.y * h))}) scale(${view.zoom})`
    }
    if (L.pane && L.pane.style.transform !== css) L.pane.style.transform = css
  }

  /** A drawn element: its rect, showing whichever of its frames is right (or nearest) at t. */
  private drawnLayer(it: TextItem, t: number): Layer | null {
    const fr = it.frames
    if (!fr || !this.doc) return null
    const key = `drawn|${it.id}|${fr.rect.x},${fr.rect.y},${fr.rect.w},${fr.rect.h}`
    let L = this.layers.get(key)
    if (!L) {
      const el = this.div('position:absolute;opacity:0')
      const { width: W, height: H } = this.doc
      Object.assign(el.style, { left: pct(fr.rect.x / W), top: pct(fr.rect.y / H), width: pct(fr.rect.w / W), height: pct(fr.rect.h / H) })
      const img = document.createElement('img')
      img.decoding = 'async'
      img.draggable = false
      img.alt = ''
      img.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block'
      el.append(img)
      this.textRoot.append(el)
      L = { key, owner: `text|${it.id}`, el, area: null, box: null, pane: null, media: img, poster: null, ready: false, sig: '' }
      this.layers.set(key, L)
    }
    const pick = this.sources.frames ? pickFrame(this.sources.frames, fr, frameIndex(fr, Math.max(0, t - it.start))) : null
    if (pick && L.sig !== pick.key) {
      // Decoded already: the swap shows at once.
      (L.media as HTMLImageElement).src = pick.img.src
      L.sig = pick.key
    }
    // Until one of its frames is ready an element shows nothing, and the item it replaces stays.
    L.ready = !!L.sig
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
      L = { key, owner: `text|${it.id}`, el, area: null, box: null, pane: null, media: img, poster: null, ready: true, sig: '' }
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

  /** How far through its transition in an item is at t: opacity and clipping. */
  private fx(it: VisualItem | CardItem, t: number) {
    const main = (it.kind !== 'card' && it.follows ? this.byId[it.follows] : null) || it
    const tr = transitionOf(main)
    const p = tr.duration > 0 ? clamp((t - main.start) / tr.duration, 0, 1) : 1
    if (tr.kind === 'dissolve') return { opacity: p, clip: 'none' }
    if (tr.kind === 'wipe') return { opacity: 1, clip: `inset(0 ${((1 - p) * 100).toFixed(3)}% 0 0)` }
    return { opacity: 1, clip: 'none' }
  }

  /** A clip's own sound level at t: in with its transition in, out with the next item's. */
  private soundFade(it: VisualItem, t: number): number {
    const main = (it.follows ? this.byId[it.follows] : null) || it
    let g = 1
    const tr = transitionOf(main)
    if (tr.duration > 0) {
      const span = tr.kind === 'dip' ? tr.duration / 2 : tr.duration
      g *= clamp((t - main.start) / span, 0, 1)
    }
    const end = main.start + main.duration
    const next = this.nextOf[main.id]
    const ntr = next ? transitionOf(next) : null
    if (ntr && (ntr.kind === 'dissolve' || ntr.kind === 'wipe') && ntr.duration > 0) g *= clamp((end - t) / ntr.duration, 0, 1)
    const out = (main as VisualItem | CardItem).out
    if (out && out.kind === 'dip' && out.duration > 0) g *= clamp((end - t) / out.duration, 0, 1)
    return g
  }

  private tick() {
    if (this.destroyed) return
    this.raf = requestAnimationFrame(() => this.tick())
    const doc = this.doc
    if (!doc) return
    let t = this.time
    if (this.playing && this.range && (t >= Math.min(this.range[1], doc.duration) - 1e-3 || t < this.range[0] - 0.1)) {
      this.seek(this.range[0])
      t = this.range[0]
    } else if (this.playing && t >= doc.duration) {
      if (this.loop && doc.duration > 0) {
        this.seek(0)
        t = 0
      } else {
        this.pause()
        this.t = doc.duration
        t = doc.duration
      }
    }
    this.onTime(t)
    // At the very end, keep showing the last frame. Paused, the frame the file shows there.
    const fps = doc.fps || 24
    let tv = Math.min(t, Math.max(0, doc.duration - 1e-3))
    if (!this.playing) tv = Math.min(frameFloor(tv, fps), Math.max(0, doc.duration - 1 / fps))
    const lead = this.playing ? 2.5 : 0.6
    const want = new Set<string>()
    const preview = this.preview ? this.byId[this.preview.id] as VisualItem | CardItem | undefined : undefined

    for (const p of this.visual) {
      const it = p.item
      if (preview) {
        if (it !== preview) {
          // Kept loaded behind the preview, so nothing has to load again after it.
          if (tv < it.start - lead || tv >= it.start + it.duration) continue
          const L = this.layerFor(p)
          want.add(L.key)
          L.el.style.opacity = '0'
          if (L.media instanceof HTMLVideoElement) { if (!L.media.paused) L.media.pause(); L.media.muted = true }
          continue
        }
        const L = this.layerFor({ ...p, z: 1500 })
        want.add(L.key)
        L.el.style.opacity = String(it.kind !== 'card' && it.opacity != null && !p.main ? it.opacity : 1)
        L.el.style.clipPath = 'none'
        if (it.kind === 'clip' && L.media instanceof HTMLVideoElement) this.showFrame(L.media, it, this.preview!.src, this.preview!.until ?? null)
        continue
      }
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
          this.showFrame(L.media, it, it.src_in)
        }
        continue
      }
      const fx = this.fx(it, tv)
      const opacity = fx.opacity * (it.kind !== 'card' && it.opacity != null ? it.opacity : 1)
      L.el.style.opacity = String(opacity)
      L.el.style.clipPath = fx.clip
      if (it.kind !== 'card') this.look(L, it, tv)
      if (it.kind === 'clip' && L.media instanceof HTMLVideoElement) this.sync(L.media, it, tv)
    }

    for (const [n, it] of this.texts.entries()) {
      const end = it.start + it.duration
      if (tv < it.start - lead || tv >= end) continue
      const L = it.frames ? this.drawnLayer(it, tv) : this.textLayer(it)
      if (!L) continue
      want.add(L.key)
      // Stacked in timeline order, as the export lays them, however recently a layer was made.
      const z = String(n + 1)
      if (L.el.style.zIndex !== z) L.el.style.zIndex = z
      let o = tv >= it.start && !preview ? 1 : 0
      if (o && it.fade_in && it.fade_in > 0) o = Math.min(o, clamp((tv - it.start) / it.fade_in, 0, 1))
      if (o && it.fade_out && it.fade_out > 0) o = Math.min(o, clamp((end - tv) / it.fade_out, 0, 1))
      const shift = this.textShift.get(it.id)
      const fr = it.frames
      // A drag's shift is a fraction of the frame; a drawn layer is only its rect, so it is scaled to that.
      const sx = fr && this.doc ? this.doc.width / fr.rect.w : 1
      const sy = fr && this.doc ? this.doc.height / fr.rect.h : 1
      let transform = shift ? `translate(${pct(shift[0] * sx)}, ${pct(shift[1] * sy)})` : ''
      if (fr?.moves && this.doc) {
        // Keyframed position, turn, size and opacity: the exporter moves the same frame with the same numbers.
        const m = movedAt(it.motion, Math.max(0, tv - it.start), it.duration, this.doc.width, this.doc.height)
        const b = it.image?.bbox || fr.rect
        const ox = ((b.x + b.w / 2 - fr.rect.x) / fr.rect.w) * 100
        const oy = ((b.y + b.h / 2 - fr.rect.y) / fr.rect.h) * 100
        L.el.style.transformOrigin = `${ox}% ${oy}%`
        transform += ` translate(${(m.dx / fr.rect.w) * 100}%, ${(m.dy / fr.rect.h) * 100}%) rotate(${m.rotation}deg) scale(${m.scale})`
        o *= m.opacity
      }
      L.el.style.opacity = String(o)
      L.el.style.transform = transform.trim()
    }

    // An item's old take keeps its picture until the new one has a frame.
    const waiting = new Set([...this.layers.values()].filter(L => want.has(L.key) && !L.ready).map(L => L.owner))
    for (const [key, L] of [...this.layers]) {
      if (want.has(key)) continue
      if (waiting.has(L.owner) && L.ready) {
        // Still on screen, but no longer playing or heard.
        if (L.media instanceof HTMLVideoElement) { if (!L.media.paused) L.media.pause(); L.media.muted = true }
        continue
      }
      this.dropLayer(key)
    }

    // Dip to a color: the outgoing item fades to it, the incoming one fades up from it.
    let dip = 0
    let dipColor = '#000'
    if (!preview) {
      for (const { item: it, main } of this.visual) {
        if (!main) continue
        const out = it.out
        const end = it.start + it.duration
        if (out && out.kind === 'dip' && out.duration > 0 && tv >= end - out.duration && tv < end) {
          dip = (tv - (end - out.duration)) / out.duration
          dipColor = out.color || '#000'
        }
        const tr = transitionOf(it)
        const half = tr.duration / 2
        if (tr.kind === 'dip' && half > 0 && tv >= it.start && tv < it.start + half) {
          dip = 1 - (tv - it.start) / half
          dipColor = tr.color || '#000'
        }
      }
    }
    this.dipEl.style.opacity = String(dip)
    this.dipEl.style.background = dipColor
  }

  /** Paused on the source frame on screen at source time `s`. */
  private showFrame(v: HTMLVideoElement, it: VisualItem, s: number, until: number | null = it.hold ? null : it.src_out) {
    if (!v.paused) v.pause()
    if (!v.muted) v.muted = true
    const target = seekTarget(s, takeFps(this.doc, it), until, it.media_duration)
    if (!v.seeking && v.readyState >= 1 && Math.abs(v.currentTime - target) > 0.25 / takeFps(this.doc, it)) v.currentTime = target
  }

  private sync(v: HTMLVideoElement, it: VisualItem, t: number) {
    const lt = sourceTime(it, t)
    // Past the end of its window the clip holds its last frame.
    const window = it.hold || !it.speed ? 0 : (it.src_out - it.src_in) / it.speed
    const held = it.hold || (t - it.start) >= window - 1e-4
    const silent = this._muted || !this.playing || held || !!it.mute || it.has_audio === false
    if (v.muted !== silent) v.muted = silent
    if (!silent) {
      const vol = clamp(dbToGain(it.volume_db || 0) * this.soundFade(it, t), 0, 1) * this._volume
      if (Math.abs(v.volume - vol) > 0.005) v.volume = vol
    }
    if (this.playing && !held) {
      const rate = clamp(it.speed || 1, 0.0625, 16)
      if (v.playbackRate !== rate) v.playbackRate = rate
      if (v.paused) {
        if (!v.seeking && Math.abs(v.currentTime - lt) > 0.05) v.currentTime = lt
        void v.play().catch(() => {})
      } else if (!v.seeking && Math.abs(v.currentTime - lt) > 0.15 * Math.max(1, rate)) {
        v.currentTime = lt
      }
    } else {
      this.showFrame(v, it, lt)
    }
  }
}
