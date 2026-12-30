// What is said, on the strip: the words of every voice inside its own block,
// what a dragged edge catches on, and the close-up of the words around it.
// ProductionTimeline owns the drags and tells this where things are.
import { computed, onBeforeUnmount, shallowRef, watch, type ComputedRef, type Ref } from 'vue'
import type { AudioItem, TimelineItem, VisualItem } from './types'
import { fetchSpeech } from './api'
import { cutPoints, frameFloor, isBed, rowsOf, type Side } from './timeline'
import { Player } from './player'
import { useEditor } from './useProductionEditor'
import { catchOn, hasSound, heardOf, layoutWords, placeWords, stopLabel, voiceStops, wordAt, wordStops, bareWord, type Heard, type PlacedWord, type Run, type Speech, type Stop } from './words'

type Voice = AudioItem | VisualItem
interface Source { srcIn: number; srcOut: number }
/** What is being dragged, as far as it moves words. */
export type WordDrag = { kind: 'move'; id: string } | { kind: 'trim'; id: string; plan: Source; into?: { id: string; plan: Source } | null } | { kind: 'slide'; id: string; side?: Side | null }
export interface WordBlock { runs: Run[]; ticks: number[]; wave: { width: number; d: string } | null }

interface MovingEnd { t: number; atEnd: boolean; stops: Stop[] }

interface Strip {
  scroller: Ref<HTMLElement | null>
  pps: ComputedRef<number>
  x: (t: number) => number
  drag: Ref<WordDrag | null>
  /** Where an item is drawn now, a drag included. */
  place: (it: TimelineItem) => { start: number; duration: number }
  isSelected: (it: TimelineItem) => boolean
  /** The outline of a recording's sound, once it is there. */
  peaks: (it: Voice) => Float32Array | null | undefined
  /** The beats of a recording; undefined until they are known. */
  beatsOf: (mediaId: number) => readonly number[] | undefined
  beats: ComputedRef<readonly number[]>
}

/** Zoomed in this far (pixels a second), the words on the strip can be read; below it a drag shows a close-up. */
const READABLE = 80
/** Room at both ends of a block, and on a selected one, where it has grips. */
const PAD = 4
const GRIP = 13

let pen: CanvasRenderingContext2D | null = null
const widths = new Map<string, number>()
/** How wide a word is written on a block, or at another size in pixels. */
export function textWidth(s: string, size = 11): number {
  if (size !== 11) return (textWidth(s) * size) / 11
  let w = widths.get(s)
  if (w == null) {
    pen ||= document.createElement('canvas').getContext('2d')
    if (!pen) return s.length * 6
    pen.font = `500 11px ${getComputedStyle(document.body).fontFamily}`
    if (widths.size > 20_000) widths.clear()
    widths.set(s, w = Math.ceil(pen.measureText(s).width * 10) / 10)
  }
  return w
}

export function useWords(strip: Strip) {
  const editor = useEditor()
  const { state } = editor
  const fps = computed(() => state.timeline?.fps || 24)
  const rows = computed(() => rowsOf(state.timeline))

  // ---- what is known ---------------------------------------------------------------------

  const speech = shallowRef<Record<number, Speech>>({})
  const asked = new Set<number>()
  const timers = new Set<ReturnType<typeof setTimeout>>()
  let gone = false
  async function ask(id: number, wait = 3000) {
    try {
      const got = await fetchSpeech(id)
      if (gone) return
      speech.value = { ...speech.value, [id]: got }
      if (got.state !== 'pending' && got.state !== 'failed') return
    } catch { if (gone) return }
    // Not listened to yet, or to be tried again: it is asked for again now and then, less and less often.
    const timer = setTimeout(() => { timers.delete(timer); void ask(id, Math.min(wait * 1.6, 60_000)) }, wait)
    timers.add(timer)
  }
  watch(() => [...rows.value.main, ...rows.value.audio].filter(hasSound).map(i => i.media_id).join(), () => {
    for (const it of [...rows.value.main, ...rows.value.audio]) {
      if (!hasSound(it) || asked.has(it.media_id)) continue
      asked.add(it.media_id)
      void ask(it.media_id)
    }
  }, { immediate: true })
  onBeforeUnmount(() => { gone = true; timers.forEach(clearTimeout) })
  // The video was laid out without words that are here by now: its captions come with them. Once each, whatever comes of it.
  const told = new Set<number>()
  watch(() => (state.timeline?.unheard || []).filter(id => speech.value[id]?.state === 'words' && !told.has(id)), ids => {
    if (!ids.length) return
    ids.forEach(id => told.add(id))
    void editor.refresh()
  }, { immediate: true })

  /** Everything in which somebody is heard speaking. A long recording with a steady beat is a song. */
  const voices = computed<Voice[]>(() => ([...rows.value.main, ...rows.value.audio] as TimelineItem[]).filter(hasSound).filter(it => {
    const s = speech.value[it.media_id]
    if (it.mute || !s || s.state === 'none' || s.state === 'skipped') return false
    return it.kind !== 'audio' || !isBed(it) || (s.state === 'words' && strip.beatsOf(it.media_id)?.length === 0)
  }))

  /** The part of its recording an item plays, as it is drawn now. */
  function heardNow(it: Voice): Heard {
    const h = { ...heardOf(it), start: strip.place(it).start }
    const d = strip.drag.value
    // A cut that is moved trims the shot after it as well.
    if (d?.kind === 'trim' && d.into?.id === it.id) return { ...h, from: d.into.plan.srcIn, to: d.into.plan.srcOut }
    if (d?.id !== it.id) return h
    if (d.kind === 'trim') return { ...h, from: d.plan.srcIn, to: d.plan.srcOut }
    if (d.kind === 'slide' && d.side) {
      const from = d.side === 'start' ? h.from + (h.start - it.start) * h.speed : h.from
      return { ...h, from, to: from + strip.place(it).duration * h.speed }
    }
    return h
  }
  const spoken = computed<Record<string, PlacedWord[]>>(() => Object.fromEntries(voices.value.map(v => [v.id, placeWords(v.id, speech.value[v.media_id].words, heardNow(v))])))
  const allWords = computed(() => Object.values(spoken.value).flat())

  // ---- inside the blocks -----------------------------------------------------------------

  const blocks = computed<Record<string, WordBlock>>(() => Object.fromEntries(voices.value.filter(v => spoken.value[v.id].length).map(v => {
    const p = strip.place(v)
    const words = spoken.value[v.id]
    const pad = strip.isSelected(v) ? GRIP : PAD
    const at = (t: number) => (t - p.start) * strip.pps.value
    const width = p.duration * strip.pps.value
    const runs = layoutWords(words, at, s => textWidth(s), pad, width - pad)
    // A mark for each word, where they are not all in one another's way.
    const ticks = v.kind === 'audio' && words.length * 7 < width ? words.map(w => Math.round(at(w.at))) : []
    return [v.id, { runs, ticks, wave: v.kind === 'audio' ? outline(v, width) : null }]
  })))

  /** A voice's sound from the bottom up, on a field 14 high: the words are over it. */
  function outline(v: Voice, width: number) {
    const data = strip.peaks(v)
    if (!data?.length) return null
    const { from, speed } = heardNow(v)
    let top = 0.01
    for (const p of data) if (p > top) top = p
    const step = Math.max(2, Math.ceil(width / 1500))
    const parts = ['M0 14']
    for (let px = 0; px <= width; px += step) {
      const a = (from + (px / strip.pps.value) * speed) * Player.PEAKS_PER_SECOND
      const b = a + (step / strip.pps.value) * speed * Player.PEAKS_PER_SECOND
      let loud = 0
      for (let i = Math.floor(a); i <= b; i++) loud = Math.max(loud, data[i] || 0)
      parts.push(`L${px} ${(14 - 13 * Math.sqrt(loud / top)).toFixed(1)}`)
    }
    return { width: Math.max(1, width), d: `${parts.join('')}L${width} 14Z` }
  }

  /** The word said at the playhead, by voice. */
  const now = computed<Record<string, string | null>>(() => Object.fromEntries(voices.value.map(v => [v.id, strip.drag.value ? null : wordAt(spoken.value[v.id], state.t)?.key ?? null])))

  // ---- what an edge catches on -------------------------------------------------------------

  /** The edge being dragged, or the playhead being scrubbed: where it is, and what it is caught on. */
  const edge = shallowRef<{ t: number; stop: Stop | null; scrub?: boolean } | null>(null)

  // Read when it is needed: a sound can be moved while the video plays.
  const playhead = (): Stop => ({ get t() { return state.t }, kind: 'playhead' })
  const beatStops = (): Stop[] => strip.beats.value.map(t => ({ t, kind: 'beat' }))
  const cutStops = (): Stop[] => cutPoints(state.timeline).map(t => ({ t, kind: 'cut' }))
  /** What is said, by where it is before the drag. A voice that is trimmed catches on its own words too, on those cut off before as well. */
  function saidStops({ without, trimmed, only }: { without?: string; trimmed?: string; only?: string } = {}): Stop[] {
    return voices.value.filter(v => v.id !== without && (!only || v.id === only)).flatMap(v => {
      const s = speech.value[v.media_id]
      return s.state === 'words'
        ? wordStops(placeWords(v.id, s.words, heardOf(v), v.id === trimmed), fps.value)
        : voiceStops(strip.peaks(v), heardOf(v), Player.PEAKS_PER_SECOND, fps.value)
    })
  }
  /** For one end of a shot. Its start stays where it is when it is pulled, so only its own sound says where it goes. */
  const stopsForTrim = (it: TimelineItem, side: Side) => (side === 'end'
    ? [playhead(), ...beatStops(), ...saidStops({ trimmed: it.id })]
    : [playhead(), ...saidStops({ trimmed: it.id, only: it.id })])
  const stopsForCut = () => [playhead(), ...beatStops(), ...saidStops()]
  /** For the ends of something placed in time that move, by where they are: the one that is pulled, or both. Moved whole, it is its start that goes on a word. */
  function endsForSlide(it: TimelineItem, side: Side | null): MovingEnd[] {
    const stops = [playhead(), ...cutStops(), ...(it.kind === 'audio' && isBed(it) ? [] : beatStops())]
    const said = [...stops, ...saidStops(side ? { trimmed: it.id } : { without: it.id })]
    const end = { t: it.start + it.duration, atEnd: true, stops: side ? said : stops }
    return side === 'end' ? [end] : [{ t: it.start, atEnd: false, stops: said }, ...(side ? [] : [end])]
  }
  /** What one of the ends catches on when they move by `dt`: by the same rule as one edge, whichever end it is at. */
  function catchEnds(ends: readonly MovingEnd[], dt: number, free: boolean) {
    const caught = ends.flatMap(end => { const stop = catchAt(end.t + dt, end.stops, free); return stop ? [{ end, stop, off: Math.abs(end.t + dt - stop.t) }] : [] }).sort((a, b) => a.off - b.off)
    return caught.find(c => c.stop.kind === 'playhead') || caught.find(c => c.stop.kind !== 'beat') || caught[0] || null
  }
  /** Where `t` goes; with `free` (Alt), nowhere. */
  const catchAt = (t: number, stops: readonly Stop[], free = false) => (free ? null : catchOn(t, stops, strip.pps.value))
  /** For a keyframe on the dope sheet, which has its own rule for the other keys. */
  const catchKey = (t: number, free: boolean) => catchAt(t, stopsForCut(), free)

  /** The edge is at `t`. It is only caught when it could go all the way: `short` says how far off it ended up. */
  function show(t: number, stop: Stop | null, short = stop ? t - stop.t : 0) {
    edge.value = { t, stop: Math.abs(short) < 0.6 / fps.value ? stop : null }
  }
  const scrub = (t: number) => { edge.value = { t: Math.max(0, Math.min(state.timeline?.duration || 0, t)), stop: null, scrub: true } }
  const clear = () => { edge.value = null }

  const label = computed(() => {
    const e = edge.value
    if (!e) return ''
    if (e.stop) return stopLabel(e.stop)
    const word = wordAt(allWords.value, e.t)
    return word ? `${word.sure ? 'in' : 'near'} “${bareWord(word.text)}”` : ''
  })

  // ---- the close-up ------------------------------------------------------------------------

  const NOTES: Partial<Record<Speech['state'], string>> = { pending: 'Listening for words…', unclear: 'No words for this language yet' }
  const closeUp = computed(() => {
    const e = edge.value
    const el = strip.scroller.value
    if (!e || !el || strip.pps.value >= READABLE) return null
    const lines = voices.value.flatMap(v => {
      const { state: known } = speech.value[v.media_id]
      const words = spoken.value[v.id].filter(w => w.end > e.t - 1.2 && w.at < e.t + 1.2)
      const p = strip.place(v)
      if (!words.length && (known === 'words' || p.start > e.t || p.start + p.duration < e.t)) return []
      const data = strip.peaks(v)
      const h = heardNow(v)
      let top = 0.01
      if (data) for (const x of data) if (x > top) top = x
      const loud = (t: number) => (!data || t < p.start || t > p.start + p.duration ? 0 : Math.sqrt((data[Math.floor((h.from + (t - h.start) * h.speed) * Player.PEAKS_PER_SECOND)] || 0) / top))
      return [{ id: v.id, words, note: words.length ? undefined : NOTES[known], loud }]
    })
    if (!lines.length) return null
    // Those who take turns share a line; there is a second one while two talk at once.
    const shared: typeof lines = []
    for (const l of lines) {
      const i = shared.findIndex(s => s.words.length && l.words.length && (s.words[s.words.length - 1].end <= l.words[0].at || l.words[l.words.length - 1].end <= s.words[0].at))
      if (i < 0) { shared.push(l); continue }
      const s = shared[i]
      shared[i] = { ...s, words: [...s.words, ...l.words].sort((a, b) => a.at - b.at), loud: t => Math.max(s.loud(t), l.loud(t)) }
    }
    const r = el.getBoundingClientRect()
    return { t: e.t, stop: e.stop, label: label.value, fps: fps.value, x: r.left + strip.x(e.t) - el.scrollLeft, y: r.top, lines: shared.slice(0, 2) }
  })

  // ---- going to a word ---------------------------------------------------------------------

  const goTo = (w: PlacedWord) => editor.visit(frameFloor(w.at, fps.value))
  /**
   * The word a press on a block is for. A finger gets the nearest, which leaves little of the block
   * to tap: on a word the playhead is at already, a tap is for the block.
   */
  function pressed(e: MouseEvent): PlacedWord | null {
    const block = e.currentTarget as HTMLElement
    const touch = (e as PointerEvent).pointerType === 'touch'
    // By where it is: the block holds the pointer for a drag, so the click is the block's, not the word's.
    const off = (el: Element) => {
      const r = el.getBoundingClientRect()
      const aside = Math.max(r.left - e.clientX, e.clientX - r.right, 0)
      return touch || (e.clientY >= r.top && e.clientY <= r.bottom) ? aside : Infinity
    }
    const el = [...block.querySelectorAll<HTMLElement>('[data-word]')].filter(n => off(n) <= (touch ? 24 : 0)).sort((a, b) => off(a) - off(b))[0]
    const word = el && allWords.value.find(w => w.key === el.dataset.word)
    return word && !(touch && Math.abs(frameFloor(word.at, fps.value) - state.t) < 0.5 / fps.value) ? word : null
  }
  /** On to the next word (1) or back to the one before (-1); false when there is none. */
  function step(way: 1 | -1): boolean {
    const half = 0.5 / fps.value
    const words = [...allWords.value].sort((a, b) => a.at - b.at)
    const at = (w: PlacedWord) => frameFloor(w.at, fps.value)
    const to = way > 0 ? words.find(w => at(w) > state.t + half) : words.reverse().find(w => at(w) < state.t - half)
    if (to) goTo(to)
    return !!words.length
  }

  return { blocks, now, edge, label, closeUp, stopsForTrim, stopsForCut, endsForSlide, catchEnds, catchAt, catchKey, show, scrub, clear, goTo, pressed, step }
}
