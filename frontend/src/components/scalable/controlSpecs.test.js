import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  DRAFT_EDGE, changedProps, controlChangeNote, controlSpecs, estimateTimes, paceFor, sameValue, savedProps, smallFirstAtRest,
} from './controlSpecs.js'

const item = {
  id: 7,
  asset_id: 40,
  sidecars: [{
    format: 'scalable_image.source',
    status: 'available',
    props_schema: {
      t: { type: 'float' },
      title: { type: 'str', display_name: 'Title', default: 'Hello' },
      halftone: { type: 'int', display_name: 'Halftone', validation: { min: 4, max: 80 } },
      paper: { type: 'str', display_name: 'Paper', ui: { control: 'color' } },
      ink: { type: 'str', display_name: 'Ink', ui: { control: 'color' } },
      photo: { type: 'media', display_name: 'Photo' },
      shape: { type: 'str', display_name: 'Shape', options: ['circle', 'square'] },
      grain: { type: 'bool', display_name: 'Grain' },
      seed: { type: 'int' },
    },
    props: { title: 'Velvet Hours', halftone: 14, paper: '#f4efe6', ink: '#1b1b1b', photo: { media_id: 3 }, shape: 'circle', grain: false, seed: 9 },
    added_props: ['grain'],
  }],
}
const specs = controlSpecs(item)
const saved = item.sidecars[0].props

test('controls follow the program, minus time, with a kind each', () => {
  assert.deepEqual(specs.map(spec => [spec.name, spec.kind]), [
    ['title', 'text'], ['halftone', 'number'], ['paper', 'color'], ['ink', 'color'],
    ['photo', 'media'], ['shape', 'enum'], ['grain', 'boolean'], ['seed', 'seed'],
  ])
  assert.equal(specs.find(spec => spec.name === 'halftone').step, 1)
  assert.equal(specs.find(spec => spec.name === 'grain').added, true)
  assert.deepEqual(controlSpecs({ sidecars: [] }), [])
})

test('a list prop gets no control, so a save never replaces the whole list', () => {
  const listed = {
    asset_id: 40,
    sidecars: [{
      format: 'scalable_image.source',
      status: 'available',
      props_schema: {
        halftone: { type: 'int', validation: { min: 4, max: 80 } },
        stripes: { type: 'list[str]', ui: { control: 'color' } },
        photos: { type: 'list[media]', ui: { media_kind: 'image' } },
        words: { type: 'list[str]' },
      },
      props: { halftone: 14, stripes: ['#ff0000', '#00ff00', '#0000ff'], photos: [{ media_id: 3 }], words: ['a', 'b'] },
    }],
  }
  const listSpecs = controlSpecs(listed)
  assert.deepEqual(listSpecs.map(spec => spec.name), ['halftone'])
  const listSaved = savedProps(listSpecs, listed.sidecars[0].props)
  assert.deepEqual(listSaved.stripes, ['#ff0000', '#00ff00', '#0000ff'])
  // Only what changed is sent, laid over the version's own props.
  assert.deepEqual(changedProps(listSpecs, listSaved, { ...listSaved, halftone: 20 }), { halftone: 20 })
})

test('media that is not an asset version has no controls', () => {
  const bare = { ...item, asset_id: null }
  assert.deepEqual(controlSpecs(bare), [])
  assert.deepEqual(controlSpecs({ ...bare, id: 40 }), [])
})

test('same values: colors by hex in any case, pictures by media', () => {
  assert.ok(sameValue('#AABBCC', '#aabbcc'))
  assert.ok(!sameValue('Title', 'title'))
  assert.ok(sameValue({ media_id: 3 }, { media_id: 3 }))
  assert.ok(!sameValue({ media_id: 3 }, { media_id: 4 }))
  assert.ok(!sameValue(14, '14'))
})

test('the change note says what moved, from and to', () => {
  const values = { ...saved, halftone: 40, title: 'Late show', grain: true, ink: '#FF0000', photo: { media_id: 5 } }
  assert.equal(controlChangeNote(specs, saved, values), 'Title · Halftone 14 → 40 · Ink #1B1B1B → #FF0000 · Photo · Grain false → true')
  assert.equal(controlChangeNote(specs, saved, saved), '')
})

test('colors moved onto a named palette read as one change', () => {
  const values = { ...saved, paper: '#101010', ink: '#FAFAFA', halftone: 20 }
  const palettes = [{ name: 'Night', colors: { paper: '#101010', ink: '#fafafa' } }]
  assert.equal(controlChangeNote(specs, saved, values, palettes), 'Halftone 14 → 20 · Colors → Night')
  // Bare palettes from the browser are named the same way, in any arrangement.
  assert.equal(controlChangeNote(specs, saved, values, [{ name: 'No. 163', colors: ['#fafafa', '#101010'] }]), 'Halftone 14 → 20 · Colors → No. 163')
  // Colors that are no palette are listed one by one.
  assert.equal(controlChangeNote(specs, saved, { ...values, ink: '#FAFAFB' }, palettes), 'Halftone 14 → 20 · Paper #F4EFE6 → #101010 · Ink #1B1B1B → #FAFAFB')
})

test('the context carries the changed values only', () => {
  assert.deepEqual(changedProps(specs, saved, { ...saved, halftone: 30, paper: '#F4EFE6' }), { halftone: 30 })
})

test('pacing: sharp on every change, small then sharp, or once at rest', () => {
  assert.equal(paceFor({}, 1400), 'live')
  assert.equal(paceFor({ 1400: 200, [DRAFT_EDGE]: 50 }, 1400), 'live')
  assert.equal(paceFor({ 1400: 2000, [DRAFT_EDGE]: 300 }, 1400), 'draft')
  assert.equal(paceFor({ 1400: 2000 }, 1400), 'draft')
  assert.equal(paceFor({ 1400: 9000, [DRAFT_EDGE]: 2000 }, 1400), 'rest')
  // The sharp size is the one the picture is drawn at.
  assert.equal(paceFor({ 1400: 200, 2560: 900, [DRAFT_EDGE]: 50 }, 2560), 'draft')
})

test('at rest, a small frame first only when it is much the quicker', () => {
  assert.equal(smallFirstAtRest({ 1400: 9000, [DRAFT_EDGE]: 2000 }, 1400, false), true)
  assert.equal(smallFirstAtRest({ 1400: 3000, [DRAFT_EDGE]: 2000 }, 1400, false), false)
  assert.equal(smallFirstAtRest({ 1400: 9000, [DRAFT_EDGE]: 2000 }, 1400, true), false)
})

test("a preview's cost is guessed from the version's own render by pixels", () => {
  const times = estimateTimes({ ms: 4000, width: 2800, height: 2000 }, [350, 1400, 2800])
  assert.deepEqual(times, { 350: 63, 1400: 1000, 2800: 4000 })
  assert.deepEqual(estimateTimes(null, [350]), {})
  assert.deepEqual(estimateTimes({ ms: 0, width: 10, height: 10 }, [350]), {})
  // Known before the first turn: a heavy program starts small-then-sharp.
  assert.equal(paceFor(times, 1400), 'draft')
})
