import test from 'node:test'
import assert from 'node:assert/strict'
import { catchOn, layoutWords, placeWords, stopLabel, voiceStops, wordAt, wordStops, type Stop, type Word } from './words.ts'

const word = (text: string, start: number, end: number, sure = true): Word => ({ text, start, end, sure })
/** "Each cup takes four days. One to throw", as it was recorded. */
const LINE = [word('Each', 0.22, 0.46), word('cup', 0.53, 0.84), word('takes', 1.02, 1.32), word('four', 1.35, 1.68), word('days.', 1.74, 2.16), word('One', 3.14, 3.36), word('to', 3.4, 3.48), word('throw,', 3.5, 3.88)]
const heard = { start: 10, from: 0, to: 4, speed: 1 }
const width = (s: string) => s.length * 6
const read = (pps: number, right: number, words = LINE, left = 4) =>
  layoutWords(placeWords('v', words, { ...heard, start: 0 }), t => t * pps, width, left, right).map(r => r.words.map(w => w.text).join(' '))
const near = (a: number, b: number) => assert.ok(Math.abs(a - b) < 1e-4, `${a} != ${b}`)

test('words are placed by the part of the recording that is heard, at its speed', () => {
  const all = placeWords('v', LINE, heard)
  near(all[3].at, 11.35)
  assert.equal(all[0].before, Infinity)
  near(all[4].after, 0.98)
  // Trimmed to start at "takes", and twice as fast.
  const cut = placeWords('v', LINE, { start: 5, from: 1, to: 2.5, speed: 2 })
  assert.deepEqual(cut.map(w => w.text), ['takes', 'four', 'days.'])
  near(cut[1].at, 5.175)
  // A trim can go back to the words it cut off.
  assert.equal(placeWords('v', LINE, { start: 5, from: 1, to: 2.5, speed: 2 }, true).length, LINE.length)
  assert.equal(wordAt(all, 11.4)?.text, 'four')
  assert.equal(wordAt(all, 12.5), null)
})

test('zoomed in every word stands at its own place, zoomed out only whole words show, the first after a pause first', () => {
  assert.deepEqual(read(300, 1200), LINE.map(w => w.text))
  // 33 pixels a second: a 36-second video on a laptop.
  assert.deepEqual(read(33, 130), ['Each cup takes', 'One'])
  for (const pps of [10, 20, 33, 50, 80, 120]) {
    const runs = layoutWords(placeWords('v', LINE, { ...heard, start: 0 }), t => t * pps, width, 4, 4 * pps)
    runs.forEach((r, i) => {
      assert.ok(r.x + r.width <= (runs[i + 1]?.x ?? 4 * pps) + 1e-6, `${pps}: "${r.words[0].text}" runs into what follows`)
      assert.equal(r.width, width(r.words.map(w => w.text).join(' ')))
    })
  }
})

test('without room for the first word there is a part of it or nothing, never a later word', () => {
  const long = [word('Geschirrspülmaschinengeeignet', 0, 1.9), word('und', 2.2, 2.4)]
  const runs = layoutWords(placeWords('v', long, { ...heard, start: 0 }), t => t * 20, width, 4, 80)
  assert.deepEqual(runs.map(r => [r.x, r.width, r.words.length]), [[4, 76, 1]])
  assert.deepEqual(read(5, 20), [])
})

test('an edge catches on a word, three frames before it, and after the last one before a pause', () => {
  const stops = wordStops(placeWords('v', LINE, heard), 24)
  const of = (text: string) => stops.filter(s => s.word!.text === text).map(s => [s.kind, Math.round(s.t * 24)])
  // "four" is said at 11.35 s, in frame 272: none of it is cut off.
  assert.deepEqual(of('four'), [['word', 272], ['before', 269]])
  assert.deepEqual(of('days.'), [['word', 281], ['before', 278], ['after', 295]])
  // A short pause has one place in it: just before what comes next.
  const short = wordStops(placeWords('v', [word('yes', 0.5, 1), word('no', 1.2, 1.5)], { ...heard, start: 0 }), 24)
  assert.deepEqual(short.map(s => [s.word!.text, s.kind]), [['yes', 'word'], ['yes', 'before'], ['no', 'word'], ['no', 'before'], ['no', 'after']])
  // Right behind "to" there is no place before "throw".
  assert.deepEqual(of('throw,').map(s => s[0]), ['word', 'after'])
})

test('a word whose time is not sure is not caught on', () => {
  const words = LINE.map(w => (w.text === 'four' ? { ...w, sure: false } : w))
  assert.ok(!wordStops(placeWords('v', words, heard), 24).some(s => s.word!.text === 'four'))
})

test('the playhead wins, then the nearest; a beat gives way to speech', () => {
  const w = placeWords('v', LINE, heard)[3]
  const stops: Stop[] = [{ t: 11.36, kind: 'beat' }, { t: 11.333, kind: 'word', word: w }, { t: 11.208, kind: 'before', word: w }, { t: 11.5, kind: 'playhead' }]
  assert.equal(catchOn(11.36, stops, 33)?.kind, 'playhead')
  assert.equal(catchOn(11.36, stops, 100)?.kind, 'word')
  assert.equal(catchOn(11.25, stops, 40)?.kind, 'before')
  assert.equal(catchOn(11.36, stops.slice(0, 1), 100)?.kind, 'beat')
  assert.equal(catchOn(11.42, stops, 200), null)
  assert.equal(stopLabel(stops[2]), 'just before “four”')
  assert.equal(stopLabel({ t: 0, kind: 'after', word: placeWords('v', LINE, heard)[4] }), 'just after “days”')
})

test('without words, an edge catches where the voice starts and stops', () => {
  const peaks = new Float32Array(60 * 4).fill(0.004)
  peaks.fill(0.5, 60, 90)
  peaks.fill(0.5, 100, 120) // a breath apart, one stretch
  peaks.fill(0.5, 180, 210)
  const stops = voiceStops(peaks, { start: 10, from: 0.5, to: 3.2, speed: 1 }, 60, 24)
  assert.deepEqual(stops.map(s => [s.kind, s.t]), [['starts', 10.5], ['stops', 11.5], ['starts', 12.5]])
  assert.deepEqual(voiceStops(null, heard, 60, 24), [])
})
