import assert from 'node:assert/strict'
import test from 'node:test'
import { captionLines, captionedPieces, matchCaptions, unlikeCaptions, paste, rehomed, separateSound, shotFor, soundsBehind, addClips, addSound, addWords, cutsInside, duplicate, duplicateSound, duplicateOver, canDuplicate, evenSound, heardRanges, matchTexts, removeTemplate, repeatToEnd, restoreTemplate, repeatsToEnd, replaceSound, settledGain, split, splitAtCuts, splitSound, splitSoundTime, splitTime, swapClip, unlikeTexts, withoutPauses } from './adding.ts'
import { diffPaths, emptyEdits, hasEdits, mergeEdits, normalizeEdits, patchEdits, rebaseEdits, setAdded, tidyEdits } from './edits.ts'
import { beatTimes, valueInEffect, canPull, canSlide, hasCaptions, lineToSay, moveManyTo, planRoll, planSlide, planSoundTrim, planTextTrim, previewLayout } from './timeline.ts'
import { record, undoStep } from './history.ts'
import type { AudioItem, TextItem, TextStyle, Timeline, VisualItem } from './types'

const clip = (over: Partial<VisualItem> = {}): VisualItem => ({
  id: 'stalls', kind: 'clip', track: 'V1', label: 'Stalls', slot: 'stalls', take: 't1', media_id: 3, start: 2, duration: 3, src_in: 1, src_out: 4,
  speed: 1, hold: false, media_duration: 5, area: { x: 0, y: 0, w: 1280, h: 720 }, source_crop: { x: 0, y: 0, w: 1, h: 1 },
  frame: { mode: 'fill', zoom: 1, x: 0, y: 0 }, ...over,
})
const music: AudioItem = { id: 'music', kind: 'audio', track: 'audio', slot: 'm', take: 't1', media_id: 9, start: 1, duration: 4, src_in: 0.5, src_out: 4.5,
  gain_db: 0, fade_in: 0, fade_out: 0, envelope: [], media_duration: 10 }
const doc = (main: any[], audio: any[] = []): Timeline => ({
  width: 1280, height: 720, fps: 24, background: '#000', duration: 8, params: [], orphans: [],
  tracks: [{ id: 'V1', kind: 'video', items: main }, { id: 'audio', kind: 'audio', items: audio }],
  slots: { stalls: { kind: 'clip', chosen: 't1', takes: [{ id: 't1', media_id: 3 }, { id: 't4', media_id: 8 }] } },
})

test('splitting a clip ends it at the cut and plays the rest behind it', () => {
  const it = clip()
  const d = doc([it])
  assert.equal(splitTime(d, it, 3), 3)
  assert.equal(splitTime(d, it, 2.05), null)
  assert.equal(splitTime(d, music, 3), null)
  const { id, change } = split(d, it, 3)
  const e = change(emptyEdits())
  assert.deepEqual(e.overrides, { stalls: { out_delta: -2, trim_take: 't1' } })
  assert.deepEqual(e.added?.[id], { kind: 'shot', label: 'Stalls', slot: 'stalls', src: [2, 4], after: 'stalls', piece_of: 'stalls' })
})

test('the second piece keeps the speed, framing, sound and held end', () => {
  const it = clip({ speed: 2, duration: 2.5, freeze: 1, frame: { mode: 'fit', zoom: 1.5, x: 0.2, y: 0 }, volume_db: -6, ov: { out_delta: -1, trim_take: 't1', freeze: 1 } })
  const { id, change } = split(doc([it]), it, 3)
  const e = change(emptyEdits())
  assert.deepEqual(e.overrides.stalls, { out_delta: -2, trim_take: 't1', freeze: 0 })
  assert.deepEqual(e.added?.[id], { kind: 'shot', label: 'Stalls', slot: 'stalls', src: [3, 4], dur: 0.5, fit: 'fit', volume_db: -6, after: 'stalls', piece_of: 'stalls' })
  assert.deepEqual(e.overrides[id], { frame: { mode: 'fit', zoom: 1.5, x: 0.2, y: 0 }, freeze: 1, trim_take: 't1' })
})

test('a still and a card are split by their length', () => {
  const still = clip({ kind: 'still', src_in: 0, src_out: 0, speed: 0, hold: true, media_duration: null })
  const e = split(doc([still]), still, 3).change(emptyEdits())
  assert.deepEqual(e.overrides.stalls, { dur_delta: -2 })
  assert.equal(Object.values(e.added || {})[0]?.dur, 2)
  const card = { id: 'end', kind: 'card' as const, track: 'V1', color: '#102030', start: 0, duration: 2 }
  assert.deepEqual(Object.values(split(doc([card]), card, 1).change(emptyEdits()).added || {})[0], { kind: 'card', label: 'end', color: '#102030', dur: 1, after: 'end', piece_of: 'end' })
})

test('clips go in one behind the other; words and sound are added; a clip is swapped', () => {
  const d = doc([clip()])
  const made = addClips([21, 22], 'stalls')
  const e = made.change(emptyEdits())
  assert.deepEqual(made.ids.map(id => e.added?.[id]?.after), ['stalls', made.ids[0]])
  assert.deepEqual(made.ids.map(id => e.clips?.[id]), [[21], [22]])
  const w = addWords(d, 'stalls')
  assert.equal(w.change(emptyEdits()).added?.[w.id]?.over, 'stalls')
  const s = addSound(9, 1.5)
  assert.deepEqual([s.change(emptyEdits()).added?.[s.id]?.at, s.change(emptyEdits()).clips?.[s.id]], [1.5, [9]])
  assert.deepEqual(swapClip(d, clip(), 30)(emptyEdits()), { ...emptyEdits(), takes: { stalls: 't5' }, clips: { stalls: [30] } })
  // One that is a take already is only picked.
  assert.deepEqual(swapClip(d, clip(), 8)(emptyEdits()), { ...emptyEdits(), takes: { stalls: 't4' } })
  assert.equal(Object.values(duplicate(d, clip()).change(emptyEdits()).added || {})[0]?.after, 'stalls')
})

test('added things travel through undo, merging and a saved version like any edit', () => {
  const start = emptyEdits()
  const made = addClips([21], null)
  const after = made.change(start)
  const id = made.ids[0]
  assert.equal(hasEdits(after), true)
  assert.deepEqual(normalizeEdits(JSON.parse(JSON.stringify(after))), after)
  assert.deepEqual(patchEdits(after, after, start), start)
  assert.equal(diffPaths(start, after).length, 2)
  assert.deepEqual(rebaseEdits(after, after, {}), start)
  assert.deepEqual(mergeEdits(after, setAdded(start, 'added', id, null)).added, { [id]: null })
  // Undone after it was saved: the saved one is taken back.
  assert.deepEqual(rebaseEdits(start, after, {}), { ...start, added: { [id]: null }, clips: { [id]: null } })
})

test('a sound slides, and either end of it trims with the rest staying in place', () => {
  assert.equal(canSlide(music), true)
  assert.deepEqual(planSlide(music, 1, 24).edits, { shift: 1 })
  assert.equal(planSlide(music, -9, 24).start, 0)
  const head = planSoundTrim(music, 'start', 1, 24)
  assert.deepEqual([head.start, head.duration, head.edits], [2, 3, { in_delta: 1, trim_take: 't1' }])
  assert.equal(planSoundTrim(music, 'start', -9, 24).start, 0.5)
  assert.equal(planSoundTrim(music, 'end', 99, 24).duration, 9.5)
})

test('a flat video comes apart at its cuts', () => {
  const it = clip({ id: 'clip', label: 'Shot 1', slot: 'clip', start: 0, duration: 5, src_in: 0, src_out: 5 })
  const d = doc([it])
  assert.deepEqual(cutsInside(it, [0.05, 1.5, 3, 4.95]), [1.5, 3])
  const e = splitAtCuts(d, it, [1.5, 3])(emptyEdits())
  assert.deepEqual(e.overrides, { clip: { out_delta: -3.5, trim_take: 't1' } })
  const items = Object.entries(e.added || {})
  assert.deepEqual(items.map(([, a]) => a?.label), [undefined, undefined])
  assert.deepEqual(items.map(([, a]) => a?.src), [[1.5, 3], [3, 5]])
  assert.deepEqual(items.map(([, a]) => a?.after), ['clip', items[0][0]])
  assert.deepEqual(splitAtCuts(d, it, [])(emptyEdits()), emptyEdits())
})

test('words slide and stretch within the video, and keep their place in their shot', () => {
  const words = { id: 'w', kind: 'text', track: 'text', text: 'Hi', over: ['stalls'], start: 2.5, duration: 2, ov: { in_delta: 0.25 } } as any
  assert.deepEqual(planSlide(words, 1, 24, 8), { start: 3.5, duration: 2, edits: { in_delta: 1.25, out_delta: 1 }, changed: true })
  assert.equal(planSlide(words, 99, 24, 8).start, 6)
  assert.deepEqual(planTextTrim(words, 'end', 0.5, 24, 8).edits, { out_delta: 0.5 })
  assert.equal(planTextTrim(words, 'end', -9, 24, 8).duration, 0.208333)
  assert.equal(planTextTrim(words, 'start', -9, 24, 8).start, 0)
  const d = doc([clip()])
  d.tracks.push({ id: 'text', kind: 'text', items: [words] })
  // The shot (2 to 5, first in the strip) gets a second shorter: the words lose it too.
  const at = previewLayout(d, { durations: { stalls: 2 } }).at
  assert.deepEqual(at.w, { start: at.stalls.start + 0.5, duration: 1 })
})

// A style as the server sends it, cut down to what tells these apart.
const styled = (look: string, fill = '#FFFFFF') => ({ look, fill } as unknown as TextStyle)
const words = (over: Partial<TextItem> = {}): TextItem => {
  const look = over.look || 'plain'
  return {
    id: 'cap', kind: 'text', track: 'text', text: 'Fresh fish', style: 'caption', start: 2, duration: 3, size: 1, font_size: 37,
    look, color: '#FFFFFF', font: 'Inter', position: [0.5, 0.88], placed: null, look_style: styled(look, over.color), ...over,
  }
}

test('new words are drawn like the ones of their kind before them', () => {
  const d = doc([clip(), clip({ id: 'end', start: 5 })])
  d.tracks.push({ id: 'text', kind: 'text', items: [words({ style: 'title', look: 'pill', font_size: 122, placed: [0.5, 0.3] }), words({ id: 'name', look: 'outline' })] })
  const made = addWords(d, 'end')
  assert.deepEqual(made.change(emptyEdits()).overrides[made.id], { look: 'pill', style: styled('pill'), size: 2, position: [0.5, 0.3] })
  // Nothing to say where they look the way their kind does by itself.
  const plain = addWords(doc([clip()]), 'stalls')
  assert.equal(plain.change(emptyEdits()).overrides[plain.id], undefined)
  // In a video turned tall, sizes count against the short side.
  const tall = { ...d, width: 720, height: 1280, shape: [1280, 720] as [number, number] }
  tall.tracks = tall.tracks.map(t => (t.id === 'text' ? { ...t, items: [words({ style: 'title', font_size: 122, size: 2 })] } : t))
  const there = addWords(tall, 'end')
  assert.deepEqual(there.change(emptyEdits()).overrides[there.id], { look: 'plain', style: styled('plain'), size: 2 })
  const copy = duplicateOver(d, words({ look: 'pill' }))!
  assert.deepEqual(copy.change(emptyEdits()).added?.[copy.id], { kind: 'text', style: 'caption', over: 'end', text: 'Fresh fish' })
})

test('one look goes to every caption, and only to captions', () => {
  const d = doc([clip()])
  const like = words({ id: 'a', look: 'pill', color: '#FFE14D', placed: [0.5, 0.2] })
  d.tracks.push({ id: 'text', kind: 'text', items: [like, words({ id: 'b', font_size: 74, size: 2 }), words({ id: 't', style: 'title' }), words({ ...like, id: 'c' })] })
  assert.deepEqual(unlikeTexts(d, like).map(t => t.id), ['b'])
  assert.deepEqual(matchTexts(d, like)(emptyEdits()).overrides, { b: { look: 'pill', style: styled('pill', '#FFE14D'), size: 1, position: [0.5, 0.2] } })
  // A number the program put in the corner gets the look and stays there, at its size.
  const number = words({ id: 'n', font_size: 74, size: 2, placed: [0.05, 0.8], base: { position: [0.05, 0.8] } as any })
  d.tracks.pop()
  d.tracks.push({ id: 'text', kind: 'text', items: [like, number] })
  assert.deepEqual(matchTexts(d, like)(emptyEdits()).overrides, { n: { look: 'pill', style: styled('pill', '#FFE14D') } })
})

test('a sound is copied right behind itself', () => {
  const { id, change } = duplicateSound(doc([clip()], [music]), music)
  assert.deepEqual(change(emptyEdits()).added?.[id], { kind: 'audio', slot: 'm', at: 5, src: [0.5, 4.5], label: 'music' })
})

test('music too short for the video is played again to its end', () => {
  const d = { ...doc([clip()], [music]), duration: 11 }
  assert.equal(repeatsToEnd(d, music), 2)
  const e = repeatToEnd(d, music)(emptyEdits())
  assert.deepEqual(e.overrides, { music: { fade_out: 0.8 } })
  assert.deepEqual(Object.values(e.added || {}), [
    { kind: 'audio', slot: 'm', at: 4.2, src: [0.5, 4.5], label: 'music', fade_in: 0.8, fade_out: 0.8 },
    { kind: 'audio', slot: 'm', at: 7.4, src: [0.5, 4.1], label: 'music', fade_in: 0.8, fade_out: 1.5 },
  ])
  assert.equal(repeatsToEnd({ ...d, duration: 5.2 }, music), 0)
})

test('the shots\' own sound is brought to one level, lower under music', () => {
  const heard = (id: string, media_id: number, over = {}) => clip({ id, media_id, has_audio: true, ...over })
  const main = [heard('quiet', 1), heard('loud', 2), heard('silent', 3), heard('off', 4, { mute: true }), heard('right', 5)]
  const levels = { 1: -45, 2: -14.2, 3: null, 4: -10, 5: -20 }
  const alone = evenSound(doc(main), levels)
  assert.equal(alone.count, 2)
  assert.deepEqual(alone.change(emptyEdits()).overrides, { quiet: { volume_db: 12 }, loud: { volume_db: -6 } })
  assert.deepEqual(evenSound(doc(main, [music]), levels).change(emptyEdits()).overrides.loud, { volume_db: -12 })
})

test('the pauses of a talking shot are left out, and the words over it stay whole', () => {
  // A second of talk, a second of quiet, a second of talk; 10 values a second.
  const peaks = [...Array(10).fill(0.8), ...Array(10).fill(0.01), ...Array(10).fill(0.6), ...Array(10).fill(0.01), ...Array(10).fill(0.7)]
  const ranges = heardRanges(peaks, 10, 0, 5).map(r => r.map(v => Math.round(v * 100) / 100))
  assert.deepEqual(ranges, [[0, 1.15], [1.92, 3.15], [3.92, 5]])
  const it = clip({ src_in: 0, src_out: 5, duration: 5, ov: { out_delta: -1, trim_take: 't1' } })
  const e = withoutPauses(doc([it]), it, [[0, 1.15], [1.92, 3.15], [3.92, 5]])(emptyEdits())
  assert.deepEqual(e.overrides.stalls, { in_delta: 0, out_delta: -4.85, trim_take: 't1' })
  const pieces = Object.entries(e.added || {})
  assert.deepEqual(pieces.map(([, p]) => p!.src), [[1.92, 3.15], [3.92, 5]])
  assert.deepEqual([pieces[0][1]!.piece_of, pieces[1][1]!.piece_of], ['stalls', pieces[0][0]])
})

test('a new recording of a voice is played whole, whatever part of the old one was used', () => {
  const voice = { ...music, base: { src_in: 0.5, src_out: 4.5 } }
  const e = replaceSound({ ...doc([clip()], [voice]), slots: { m: { kind: 'audio', chosen: 't1', takes: [{ id: 't1', media_id: 9 }] } } }, voice, 50, 2.5)(emptyEdits())
  assert.deepEqual([e.takes, e.clips, e.overrides.music], [{ m: 't2' }, { m: [50] }, { in_delta: -0.5, out_delta: 0, shift: 0.5, trim_take: 't2' }])
})

test('a new sound comes in at a level that suits it', () => {
  const song = { ...music, id: 'song', media_duration: 30 }
  const line = { ...music, id: 'line', media_duration: 4 }
  assert.equal(settledGain(doc([clip()], [song]), song, -12), -8)
  assert.equal(settledGain(doc([clip()], [song, line]), song, -12), -18)
  assert.equal(settledGain(doc([clip()], [song, line]), line, -22), 6)
})

test('a selected sound is what is split, and both halves stay in place', () => {
  assert.equal(splitSoundTime(doc([clip()], [music]), music, 3), 3)
  assert.equal(splitSoundTime(doc([clip()], [music]), music, 1.1), null)
  const { id, change } = splitSound({ ...music, fade_out: 1, gain_db: -8 }, 3)
  const e = change(emptyEdits())
  assert.deepEqual(e.overrides.music, { out_delta: -2, trim_take: 't1', fade_out: 0 })
  assert.deepEqual(e.added?.[id], { kind: 'audio', slot: 'm', at: 3, src: [2.5, 4.5], label: 'music', piece_of: 'music', take: 't1', was_out: 4.5, anchor: 0.5, gain_db: -8, fade_out: 1 })
  // The rest of music that goes down under speech does so too.
  const low = splitSound({ ...music, envelope: [{ t: 1, db: 0 }, { t: 2, db: -10 }] }, 3)
  assert.equal(low.change(emptyEdits()).overrides[low.id]?.duck, -10)
})

test('a line added by hand goes along with its shot, also when it is moved or the shot is split', () => {
  const d = doc([clip({ id: 'a', start: 0, duration: 4 }), clip({ id: 'b', start: 4, duration: 4 })],
    [{ ...music, id: 'line', start: 5, duration: 2, media_duration: 2, ov: { on: { shot: 'b', offset: 1 } } }])
  assert.deepEqual([shotFor(d, 4.5), shotFor(d, 99)], [{ shot: 'b', offset: 0.5 }, { shot: 'b', offset: 95 }])
  const moved = (shift: number) => rehomed(d, emptyEdits(), { ...emptyEdits(), overrides: { line: { shift } } }).overrides.line
  // Backend: shot start + offset + shift.
  assert.deepEqual(moved(0.5), { shift: 0.5 })
  assert.deepEqual(moved(-3), { shift: -3, on: { shot: 'a', offset: 5 } })
  const behind = soundsBehind(d, d.tracks[0].items[1], 'b-2', 4.8)(emptyEdits())
  assert.deepEqual(behind.overrides.line, { on: { shot: 'b-2', offset: 0.2 } })
  assert.deepEqual(soundsBehind(d, d.tracks[0].items[1], 'b-2', 6)(emptyEdits()).overrides, {})
})

test('a shot gives its sound away, and copies land at the playhead with their words', () => {
  const shot = clip({ has_audio: true, volume_db: -3 })
  const apart = separateSound(doc([shot]), shot)!
  const e = apart.change(emptyEdits())
  assert.deepEqual(e.overrides, { stalls: { mute: true }, [apart.id]: { on: { shot: 'stalls', offset: 0, src: 1, take: 't1' } } })
  assert.deepEqual(e.added?.[apart.id], { kind: 'audio', slot: 'stalls', at: 2, src: [1, 4], label: 'Stalls (sound)', gain_db: -3 })
  assert.equal(separateSound(doc([]), clip({ has_audio: true, speed: 2 })), null)
  const d = doc([shot, clip({ id: 'b', start: 5, duration: 3 })], [{ ...music, id: 'ding', media_duration: 1, duration: 1 }])
  const cap = words({ id: 'cap', over: ['stalls'] })
  const made = paste(d, [shot, cap, d.tracks[1].items[0]], 'b', 6)
  const added = made.change(emptyEdits()).added!
  const [one, text, sound] = made.ids.map(id => added[id])
  assert.deepEqual([one.after, text.over, sound.at], ['b', made.ids[0], 6])
})

const captions = (over: Record<string, unknown> = {}, element: Record<string, unknown> = {}): any => ({
  id: 'caps', kind: 'graphic', track: 'text', label: 'Captions', voice: 'l', added: true, start: 4.5, duration: 2, size: 1, look: 'bold_condensed', look_style: styled('bold_condensed'),
  element: { type: 'captions', words: ['Meet'], times: [0], ends: [0.4], group: 4, mode: 'highlight', accent: '#FFD84D', at: [0.5, 0.86], ...element }, ...over,
})
const line = { ...music, id: 'l', label: 'Meet Oakley, the speaker', start: 4.5, duration: 2, media_duration: 2 }
const withText = (d: Timeline, ...items: any[]) => { d.tracks.push({ id: 'text', kind: 'text', items }); return d }

test('what is said is captioned as it is said, like the captions before it', () => {
  const d = doc([clip({ id: 'a', start: 0, duration: 4, has_audio: true }), clip({ id: 'b', start: 4, duration: 4 })], [line])
  const { ids, change } = captionLines(d, [d.tracks[0].items[0], line])
  const e = change(emptyEdits())
  assert.deepEqual(ids.map(id => e.added?.[id]), [{ kind: 'captions', voice: 'a' }, { kind: 'captions', voice: 'l' }])
  assert.deepEqual(e.overrides, {})
  // Like those the program made, whose style can be anything, and like changed ones put in by hand.
  const own = captions({ id: 'own', added: false, voice: 'x', look: 'pill', look_style: styled('pill') }, { group: 2 })
  const like = captionLines(withText({ ...d, tracks: [...d.tracks] }, own), [line])
  assert.deepEqual(like.change(emptyEdits()).overrides[like.ids[0]], { look: 'pill', style: styled('pill'), element: { group: 2 } })
  const moved = captionLines(withText({ ...d, tracks: [...d.tracks] }, captions({ voice: 'x', size: 1.5, placed: [0.5, 0.2] }, { at: [0.5, 0.2] })), [line])
  assert.deepEqual(moved.change(emptyEdits()).overrides[moved.ids[0]], { size: 1.5, position: [0.5, 0.2] })
})

test('a voice has captions by its own, or by words over it that say the same', () => {
  const d = (...items: any[]) => withText(doc([clip()], [line]), ...items)
  assert.equal(hasCaptions(d(), line), false)
  assert.equal(hasCaptions(d(captions()), line), true)
  assert.equal(hasCaptions(d(captions({ voice: 'other' })), line), false)
  assert.equal(hasCaptions(d(words({ text: 'Meet Oakley the speaker!', start: 4.5, duration: 2 })), line), true)
  assert.equal(hasCaptions(d(words({ text: 'Meet Oakley the speaker', start: 0, duration: 2 })), line), false)
  assert.equal(hasCaptions(d(words({ text: 'Oakley', start: 4.5, duration: 2 })), line), false)
  // A title that comes in as somebody else speaks says nothing of this line.
  assert.equal(hasCaptions(d(words({ text: 'Our speaker', start: 4.5, duration: 2, motion: { keys: {}, times: [0, 0.5] } })), line), false)
})

test('captions go on over the pieces of what is cut, and with its sound', () => {
  const it = clip({ id: 'a', start: 0, duration: 4, src_in: 0, src_out: 4, has_audio: true })
  const mine = captions({ voice: 'a', ov: { size: 1.2, out_delta: -0.1 } })
  const d = withText(doc([it], [line]), mine)
  const cut = splitAtCuts(d, it, [1, 2])(emptyEdits())
  const e = captionedPieces(d, emptyEdits(), cut)
  const pieces = Object.keys(cut.added || {})
  const made = Object.entries(e.added || {}).filter(([, a]) => a?.kind === 'captions')
  assert.deepEqual(made.map(([, a]) => a?.voice), pieces)
  assert.deepEqual(made.map(([id]) => e.overrides[id]), pieces.map(() => ({ size: 1.2 })))
  // Nothing twice, and nothing for what has none, or whose captions are the program's.
  assert.equal(captionedPieces(d, e, e), e)
  const whole = splitSound(line, 5.5).change(emptyEdits())
  assert.equal(captionedPieces(d, emptyEdits(), whole), whole)
  assert.equal(captionedPieces(withText(doc([it]), { ...mine, added: false }), emptyEdits(), cut), cut)
  const apart = separateSound(d, it)!
  assert.deepEqual(apart.change(emptyEdits()).added?.caps, { kind: 'captions', voice: apart.id })
  assert.deepEqual(valueInEffect(d, ['added', 'caps']), { kind: 'captions', voice: 'a' })
})

test('one look goes to all captions', () => {
  const like = captions({ id: 'one', voice: 'a', size: 1.5, look: 'pill', look_style: styled('pill'), placed: [0.5, 0.3] }, { at: [0.5, 0.3], mode: 'color' })
  const other = captions({ ov: { element: { group: 6 } } }, { group: 6 })
  const d = withText(doc([clip()], [line]), like, other, captions({ ...like, id: 'three' }))
  // One that only makes room for another is where they all are.
  const above = captions({ id: 'above' }, { at: [0.5, 0.76] })
  assert.deepEqual(unlikeCaptions(withText(doc([clip()], [line]), captions(), above), captions()), [])
  assert.equal(matchCaptions(withText(doc([clip()], [line]), captions({ size: 2 }), above), captions({ size: 2 }))(emptyEdits()).overrides.above.position, null)
  assert.deepEqual(unlikeCaptions(d, like).map(c => c.id), ['caps'])
  assert.deepEqual(matchCaptions(d, like)(emptyEdits()).overrides, { caps: { element: { group: 4, mode: 'color', accent: '#FFD84D' }, look: 'pill', style: styled('pill'), size: 1.5, position: [0.5, 0.3] } })
})

test('captions put in by hand stay where their voice is, and their ends can be pulled', () => {
  assert.deepEqual([canSlide(captions()), canPull(captions())], [false, true])
  assert.equal(canSlide(captions({ added: false })), true)
})

test('the beats of the music are known in the time of the video', () => {
  const d = doc([clip()], [{ ...music, start: 1, src_in: 0.5, src_out: 4.5, duration: 4 }])
  assert.deepEqual(beatTimes(d, { 9: [0.25, 1, 2, 5] }), [1.5, 2.5])
})

test('another clip goes only into the part it was put in', () => {
  const d = doc([clip({ id: 'a' }), clip({ id: 'a-2', start: 5 })])
  const e = swapClip(d, clip({ id: 'a-2' }), 77)(emptyEdits())
  const own = e.overrides['a-2'].slot as string
  assert.deepEqual([e.clips?.[own], e.takes[own], e.takes.stalls], [[3, 77], 't2', undefined])
})

test('a cut moves by itself', () => {
  const a = clip({ id: 'a', start: 0, src_in: 0, src_out: 2, duration: 2 }), b = clip({ id: 'b', start: 2, src_in: 1, src_out: 4 })
  const later = planRoll(a, b, 0.5, 24)
  assert.deepEqual([later.moved, later.out.duration, later.into!.duration, later.into!.edits.in_delta], [0.5, 2.5, 2.5, 0.5])
  // From its first frame on, it lasts longer at its end instead: the cut after it stays.
  const whole = planRoll(a, { ...b, src_in: 0, src_out: 3 }, -0.5, 24)
  assert.deepEqual([whole.moved, whole.out.duration, whole.into!.duration, whole.into!.edits.out_delta], [-0.5, 1.5, 3.5, 0.5])
  assert.equal(planRoll(a, { ...b, until: true }, 0.5, 24).into, null)
  assert.equal(planRoll({ ...a, media_duration: 9 }, { ...b, duration: 2, until: true }, 5, 24).moved, 1.5)
  // No further than the clip goes.
  assert.equal(planRoll(a, { ...b, src_in: 0, src_out: 5, duration: 5 }, -0.5, 24).moved, 0)
})

test('several shots move together, and a changed caption knows the line it was for', () => {
  assert.deepEqual(moveManyTo(['a', 'b', 'c', 'd'], ['c', 'b'], 0), ['b', 'c', 'a', 'd'])
  assert.deepEqual(moveManyTo(['a', 'b', 'c', 'd'], ['a', 'b'], 2), ['c', 'd', 'a', 'b'])
  const line = { ...music, id: 'l', label: 'Neighbors dig the beds.', start: 2, duration: 2, media_duration: 2 }
  const d = doc([clip()], [line])
  const cap = (text: string) => words({ start: 2, duration: 2, text, base: { text: 'Neighbors dig the beds' } as any })
  assert.equal(lineToSay(d, cap('Neighbors dig the beds over')), line)
  assert.equal(lineToSay(d, cap('neighbors dig the beds!')), null)
})

test('a split shot goes on moving over its picture, in the same colors', () => {
  const it = clip({ id: 'a', move: { kind: 'in', amount: 0.2 }, adjust: { warmth: 0.3 } } as any)
  const { id, change } = split(doc([it]), it, it.start + it.duration / 2)
  const e = change(emptyEdits())
  assert.deepEqual([e.overrides.a.move, e.overrides[id].move], [{ kind: 'in', amount: 0.2, span: [0, 0.5] }, { kind: 'in', amount: 0.2, span: [0.5, 1] }])
  assert.deepEqual(e.overrides[id].adjust, { warmth: 0.3 })
})

test('a clip taken apart at its cuts moves on from piece to piece', () => {
  const it = clip({ id: 'a', src_in: 0, src_out: 4, duration: 4, media_duration: 4, move: { kind: 'in', amount: 0.2 } } as any)
  const e = splitAtCuts(doc([it]), it, [1, 3])(emptyEdits())
  assert.deepEqual(Object.values(e.overrides).flatMap(o => (o.move ? [o.move.span] : [])), [[0, 0.25], [0.25, 0.75], [0.75, 1]])
})

test('a muted sound stays silent in its pieces and copies', () => {
  const it = { id: 'n', kind: 'audio', track: 'audio', slot: 'n', take: 't1', media_id: 9, start: 0, duration: 4, src_in: 0, src_out: 4, media_duration: 4, gain_db: 0, fade_in: 0, fade_out: 0, envelope: [], mute: true } as any
  const piece = splitSound(it, 2), copy = duplicateSound(doc([clip({ id: 'a', start: 0, duration: 9 })]), it)
  assert.deepEqual([piece.change(emptyEdits()).overrides[piece.id].mute, copy.change(emptyEdits()).overrides[copy.id].mute], [true, true])
})

test('a template is removed whole in one step, put back whole, and its parts one by one', () => {
  const tag = { id: 'q', name: 'quote' }
  const d = doc([clip()])
  d.tracks.push({ id: 'text', kind: 'text', items: [
    words({ id: 'q-marks', template: tag, part: 'marks' }), words({ id: 'q-quote', template: tag, part: 'quote' }),
    words({ id: 'cap' }),
  ] })
  d.removed = [{ id: 'q-by', kind: 'text', template: tag }]
  const before = emptyEdits()
  const after = removeTemplate(d, 'q')(before)
  // Every part, the one already out too, and nothing else.
  assert.deepEqual(after.overrides, { 'q-marks': { hidden: true }, 'q-quote': { hidden: true }, 'q-by': { hidden: true } })
  // One gesture: a single undo brings all of it back.
  const h = record({ undo: [], redo: [], base: {} }, before, after)
  assert.equal(h.undo.length, 1)
  assert.deepEqual(undoStep(h, after)!.draft.overrides, {})
  // Put back whole; a part on its own is still just that part.
  assert.deepEqual(restoreTemplate(d, 'q')(after).overrides, {})
  assert.deepEqual(removeTemplate(d, 'nope')(before), before)
})

test('a template removed in a saved version is put back after it is opened again', () => {
  // Saved with the quote removed, then opened again: the draft is empty, the parts are only in `removed`.
  const tag = { id: 'q', name: 'quote' }
  const d = doc([clip()])
  d.removed = ['q-marks', 'q-quote', 'q-by'].map(id => ({ id, kind: 'text', template: tag }))
  const draft = emptyEdits()
  // What the editor does with an edit: record it (the value in effect before), then tidy what changes nothing.
  const wanted = restoreTemplate(d, 'q')(draft)
  const { base } = record({ undo: [], redo: [], base: {} }, draft, wanted, { valueOf: p => valueInEffect(d, p) })
  const kept = tidyEdits(wanted, base)
  // Each part's saved removal is undone in the draft, not dropped as no change.
  assert.deepEqual(kept.overrides, { 'q-marks': { hidden: null }, 'q-quote': { hidden: null }, 'q-by': { hidden: null } })
  assert.equal(valueInEffect(d, ['o', 'q-quote', 'hidden']), true)
})

const arrow = (over = {}) => ({
  id: 'point', kind: 'graphic', track: 'text', label: 'Arrow', start: 2, duration: 3, size: 1, position: [0.5, 0.5], placed: null, base: { element: 'arrow', fade: null, center: [0.5, 0.5] },
  element: { type: 'arrow', start: [0.4, 0.6], end: [0.6, 0.4], bend: 0.3, color: '#FF0000' }, motion: null, ...over,
}) as any

test('a copy goes over the next shot when all of it fits there, else at its own time beside what it was made from', () => {
  const d = doc([clip({ id: 'a', start: 0, duration: 2 }), clip({ id: 'b', start: 2, duration: 1 }), clip({ id: 'c', start: 3, duration: 5, transition: { kind: 'dissolve', duration: 0.5 } } as any)])
  const place = (it: any) => { const { id, change } = duplicateOver(d, it)!; const e = change(emptyEdits()); const o = e.overrides[id] || {}; return [e.added![id]!.over, o.in_delta, o.out_delta, o.position] }
  // Words over b end in the middle of the dissolve, at 2.75: there is room for 0.75 s.
  assert.deepEqual(place(arrow({ start: 0.5, duration: 0.5 })), ['b', undefined, -0.25, undefined])
  assert.deepEqual(place(arrow({ start: 0.5, duration: 0.75 })), ['b', undefined, undefined, undefined])
  assert.deepEqual(place(arrow({ start: 0.5, duration: 1.5 })), ['a', 0.5, undefined, [0.528125, 0.55]])
  // In a video from before the second rules words stay to the end of a dissolve: b has room for all of its second.
  const { id, change } = duplicateOver({ ...d, rules: 1 } as any, arrow({ start: 0.5, duration: 1 }))!
  assert.deepEqual([change(emptyEdits()).added![id]!.over, change(emptyEdits()).overrides[id].out_delta], ['b', undefined])
  // On past the end of its shot, as the original.
  assert.deepEqual(place(words({ start: 0.5, duration: 4 })).slice(0, 3), ['a', 0.5, 2.5])
  // Words of a shot that starts in a dissolve are that shot's. Near the edge a copy is put the other way.
  assert.deepEqual(place(words({ start: 3.25, duration: 2, placed: [0.94, 0.93] })), ['c', undefined, -2.75, [0.911875, 0.88]])
  assert.deepEqual(place(arrow({ start: 4, duration: 1, placed: [0.3, 0.3] })), ['c', 0.75, -3, [0.328125, 0.35]])
})

test('a copied graphic has its settings, and what was done to it by hand done to it too', () => {
  const d = doc([clip(), clip({ id: 'end', start: 5 })])
  const made = (it: any) => { const { id, change } = duplicateOver(d, it)!; const e = change(emptyEdits()); return [e.added![id], e.overrides[id]] as any }
  const [plain, how] = made(arrow())
  assert.deepEqual(plain, { kind: 'graphic', type: 'arrow', label: 'Arrow', over: 'end', settings: { start: [0.4, 0.6], end: [0.6, 0.4], bend: 0.3, color: '#FF0000' } })
  // One that does not move says so: a new arrow draws itself on.
  assert.deepEqual(how, { motion: { enter: null, exit: null, keys: {} } })
  // Twice the size, its middle put at (0.3, 0.3): the server makes that of the settings from before.
  const [grown, by] = made(arrow({ size: 2, placed: [0.3, 0.3], element: { ...arrow().element, start: [0.1, 0.5], end: [0.5, 0.1] } }))
  assert.deepEqual([grown.settings.start, grown.settings.end], [[0.4, 0.6], [0.6, 0.4]])
  assert.deepEqual([by.size, by.position], [2, [0.3, 0.3]])
  assert.equal(made(arrow({ base: { fade: 0.4, center: [0.5, 0.5] } }))[0].fade, 0.4)
  // Captions belong to their voice.
  const captions = arrow({ element: { type: 'captions', words: ['Hi'], times: [0] } })
  assert.equal(canDuplicate(captions), false)
  assert.equal(duplicateOver(d, captions), null)
})
