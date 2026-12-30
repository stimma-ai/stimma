// The words spoken in a video: where each stands on the strip, how many can be
// read at a zoom, and what a dragged edge catches on. No DOM, no Vue.
import type { AudioItem, TimelineItem, VisualItem } from './types'

/** A word of a recording, in seconds of it; `sure`: its start can be relied on. */
export interface Word { text: string; start: number; end: number; sure: boolean }
/** What is known of the words of a recording. "none": nobody speaks in it. */
export interface Speech { state: 'pending' | 'words' | 'none' | 'unclear' | 'failed' | 'skipped'; words: Word[] }

/** A word where it is said in the video. */
export interface PlacedWord {
  key: string
  text: string
  at: number
  end: number
  sure: boolean
  /** Seconds of quiet before it and after it; endless at the ends. */
  before: number
  after: number
}

export type StopKind = 'playhead' | 'word' | 'before' | 'after' | 'starts' | 'stops' | 'cut' | 'beat'
/** A time an edge catches on. */
export interface Stop { t: number; kind: StopKind; word?: PlacedWord }

/** Quiet this long between two words is a pause. */
const PAUSE = 0.18
/** "Just before" and "just after" a word: this many frames. */
export const LEAD_FRAMES = 3
export const CATCH_PX = 6

/** The part of a recording that is heard, and when: `from` of the recording at `start` of the video. */
export interface Heard { start: number; from: number; to: number; speed: number }

export const heardOf = (it: AudioItem | VisualItem): Heard => ({ start: it.start, from: it.src_in, to: it.src_out, speed: (it as VisualItem).speed || 1 })
/** An item with sound of its own that runs along with it. */
export const hasSound = (it: TimelineItem): it is AudioItem | VisualItem => it.kind === 'audio' || (it.kind === 'clip' && !!it.has_audio && !it.hold)

/** The words of a recording at their times in the video; with `all`, those before and after the part that is heard too. */
export function placeWords(id: string, words: readonly Word[], heard: Heard, all = false): PlacedWord[] {
  const at = (s: number) => heard.start + (s - heard.from) / heard.speed
  return words.flatMap((w, i) => {
    if (!all && (w.start < heard.from - 0.04 || w.start >= heard.to - 0.04)) return []
    return [{
      key: `${id}:${i}`, text: w.text, at: at(w.start), end: at(all ? w.end : Math.min(w.end, heard.to)), sure: w.sure,
      before: i ? (w.start - words[i - 1].end) / heard.speed : Infinity,
      after: i + 1 < words.length ? (words[i + 1].start - w.end) / heard.speed : Infinity,
    }]
  })
}

/** The word being said at `t`. */
export const wordAt = (words: readonly PlacedWord[], t: number) => words.find(w => t >= w.at - 1e-3 && t < w.end) || null

/** A word without the punctuation around it. */
export const bareWord = (s: string) => s.replace(/^[\p{P}\p{S}]+|[\p{P}\p{S}]+$/gu, '') || s

// ---- reading them ----------------------------------------------------------------------

/** Words written one after another; the first stands exactly where it is said. */
export interface Run { x: number; width: number; words: PlacedWord[] }

/** Space kept free before a run that starts after a pause, or after words that are left out. */
const APART = 9

/**
 * Words as they fit between `left` and `right`, always whole. The first words after the longest
 * pauses get their places first. Between those, a word stands at its own place when it can, else
 * right behind the word before it, else it is left out.
 */
export function layoutWords(words: readonly PlacedWord[], x: (t: number) => number, width: (s: string) => number, left: number, right: number): Run[] {
  if (!words.length) return []
  const own = words.map(w => Math.max(left, x(w.at)))
  const wide = words.map(w => width(w.text))
  const space = width(' ')
  // Room for less than one word: what there is of it, or nothing, but never a later word in its stead.
  if (own[0] + wide[0] > right) return right - own[0] >= 24 ? [{ x: own[0], width: right - own[0], words: [words[0]] }] : []
  // Where text starts whatever comes before it. Each needs room for its own first word.
  const starts: number[] = []
  const order = words.map((w, i) => ({ i, quiet: i ? w.before : Infinity })).filter(o => o.quiet > PAUSE).sort((a, b) => b.quiet - a.quiet)
  for (const { i } of order) {
    const next = starts.find(s => s > i)
    const last = [...starts].reverse().find(s => s < i)
    const fits = own[i] + wide[i] <= (next == null ? right : own[next] - APART)
    if (fits && (last == null || own[last] + wide[last] <= own[i] - APART)) starts.splice(next == null ? starts.length : starts.indexOf(next), 0, i)
  }
  const runs: Run[] = []
  let end = -Infinity // where the text before ends
  let gone = true // a word was left out since
  for (let i = 0; i < words.length; i++) {
    const next = starts.find(s => s > i)
    const limit = next == null ? right : own[next] - APART
    if (starts.includes(i) || (own[i] >= end + (gone ? APART : space * 0.8) && own[i] + wide[i] <= limit)) {
      runs.push({ x: own[i], width: wide[i], words: [words[i]] })
      end = own[i] + wide[i]
      gone = false
    } else if (!gone && end + space + wide[i] <= limit) {
      const run = runs[runs.length - 1]
      run.words.push(words[i])
      run.width += space + wide[i]
      end += space + wide[i]
    } else gone = true
  }
  return runs
}

// ---- catching on them ------------------------------------------------------------------

const frameBefore = (t: number, fps: number) => Math.floor(t * fps + 1e-3) / fps
const frameAfter = (t: number, fps: number) => Math.ceil(t * fps - 1e-3) / fps

/**
 * Where an edge catches on what is said: on a word (the frame it starts in, so none of it is cut
 * off), just before it, and just after the last word before a pause. A word whose time is not
 * sure is passed over: a wrong catch is worse than none.
 */
export function wordStops(words: readonly PlacedWord[], fps: number): Stop[] {
  const lead = LEAD_FRAMES / fps
  return words.flatMap((w, i) => {
    if (!w.sure) return []
    const on = frameBefore(w.at, fps)
    const prev = words[i - 1]
    const next = words[i + 1]
    const out: Stop[] = [{ t: on, kind: 'word', word: w }]
    // Not where the word before it has not begun yet.
    if (!prev || on - lead > frameBefore(prev.at, fps) + 1e-6) out.push({ t: on - lead, kind: 'before', word: w })
    // In a short pause that would be past the place just before the next word, which is then the one there is.
    const after = frameAfter(w.end, fps) + lead
    if (w.after > PAUSE && (!next || after <= frameBefore(next.at, fps) - lead + 1e-6)) out.push({ t: after, kind: 'after', word: w })
    return out
  }).filter(s => s.t >= 0)
}

/**
 * Where a voice starts and stops, by the outline of its sound: what there is to catch on while
 * its words are not known. The same rule as `heard_ranges` on the server.
 */
export function voiceStops(peaks: Float32Array | null | undefined, heard: Heard, perSecond: number, fps: number): Stop[] {
  if (!peaks?.length) return []
  const sorted = Float32Array.from(peaks).sort()
  const line = Math.max(sorted[sorted.length - 1] * 0.08, sorted[Math.floor(sorted.length / 10)] * 2, 0.012)
  const spans: Array<[number, number]> = []
  peaks.forEach((v, i) => {
    if (v < line) return
    const last = spans[spans.length - 1]
    if (last && i - last[1] <= 0.35 * perSecond) last[1] = i + 1
    else spans.push([i, i + 1])
  })
  const at = (i: number) => heard.start + (i / perSecond - heard.from) / heard.speed
  const end = heard.start + (heard.to - heard.from) / heard.speed
  return spans.filter(([a, b]) => b - a >= 0.06 * perSecond)
    .flatMap<Stop>(([a, b]) => [{ t: frameBefore(at(a), fps), kind: 'starts' }, { t: frameAfter(at(b), fps), kind: 'stops' }])
    .filter(s => s.t >= heard.start - 1e-6 && s.t <= end + 1e-6)
}

/**
 * What an edge at `t` catches on: the playhead first, which was put there on purpose, else the
 * nearest. A beat gives way to speech and cuts: it catches only where none is close.
 */
export function catchOn(t: number, stops: readonly Stop[], pps: number): Stop | null {
  const near = stops.map(s => ({ s, px: Math.abs(s.t - t) * pps })).filter(n => n.px < CATCH_PX).sort((a, b) => a.px - b.px)
  return (near.find(n => n.s.kind === 'playhead') || near.find(n => n.s.kind !== 'beat') || near[0])?.s ?? null
}

export function stopLabel(s: Stop): string {
  const word = s.word ? `“${bareWord(s.word.text)}”` : ''
  switch (s.kind) {
    case 'word': return `on ${word}`
    case 'before': return `just before ${word}`
    case 'after': return `just after ${word}`
    case 'starts': return 'voice starts'
    case 'stops': return 'voice stops'
    case 'cut': return 'on the cut'
    case 'beat': return 'on the beat'
    case 'playhead': return 'at the playhead'
  }
}
