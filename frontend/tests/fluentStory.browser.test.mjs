import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// The main Fluent story through Tool View's prompt card as ToolView wires it: the editor,
// its Fluent menu, its marks, the lines under it and the slot's picker together, against routes
// that answer in the backend's shapes (routes/prompt_programs.py `public`, /pools, /suggest).
// Type a plain prompt, make a slot from an underline, pin a variant in its picker, add the camera
// as a slot from the row under the text, make the light a slot, set the detail level, and generate.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, cssCodeSplit: false, lib: { entry: fileURLToPath(new URL('./fixtures/fluentStory.ts', import.meta.url)), name: 'FluentStoryTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const css = output.find(item => item.type === 'asset' && item.fileName.endsWith('.css'))
const SHOTS = process.env.PROMPT_SHOTS_DIR

const CAMERA = 'dorm room with a <young man>, <camera>'
const MEN = ['young man of Korean descent with a buzz cut', 'lanky young man of Irish descent with a side part', 'young man of Nigerian descent with shoulder-length curls']
const LIGHTS = ['warm desk lamp glow', 'soft afternoon window light', 'cool overhead fluorescent light']
const VARIANTS = { young_man: MEN, light: LIGHTS }

// What the stand-in reader reads as one specific thing, and the kind it is one of.
const NAMED = { 'Eiffel Tower': 'landmark', 'Mona Lisa': null }
// The stand-in's /suggest-kind, by the words asked about.
const KINDS = { 'short bob': 'hairstyle', 'young man': 'person' }

// A stand-in backend: one choice per slot, built into the editor's view of a program as
// `public()` builds it; each slot's variants come with /pools. A named thing is read as one
// (`one`), unless the user's mode says otherwise (`kind`: its kind_of comes in, if it has one;
// the Mona Lisa, like a person, gets none).
function readSlots(prompt, modes = {}) {
  const slots = []
  const choices = []
  const re = /<([^<>{}[\]|#:=\n]+)>/g
  let m
  let n = 0
  while ((m = re.exec(prompt))) {
    n++
    const words = m[1]
    const span = [m.index, m.index + m[0].length]
    const id = words.replace(/\W+/g, '_')
    const label = words === 'light' ? 'Lighting' : words === 'young man' ? 'Young man' : words
    const mode = modes[id]?.mode
    const named = words in NAMED
    const way = mode === 'one' || (!mode && named) ? { one: true } : mode === 'kind' && NAMED[words] ? { kind_of: NAMED[words] } : {}
    const person = /\bman$/.test(words)
    slots.push({ id, n, kind: person ? 'person' : words === 'light' ? 'light' : 'free', ...(person ? { people: true } : {}), label, words, span, line: 1, ...way, ...(mode ? { mode } : {}) })
    choices.push({ id, kind: 'variants', label, slot: id })
  }
  return { key: slots.length ? `k:${slots.map(s => s.words).join('|')}` : null, slots, choices }
}
const variantsOf = (id, words) => (VARIANTS[id] || [`a ${words}`, `an old ${words}`, `a small ${words}`]).map(text => ({ text, seeds: {} }))

async function open(t, { theme = 'dark', width = 900, height = 760, mobile = false, start = '', dev = false, run = null, failing = [], kindFails = [], age = null, descent = null } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, hasTouch: mobile, isMobile: mobile, colorScheme: theme })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const calls = { prepare: [], suggest: [], pools: [], remove: [], unremove: [], kind: [] }
  // Slots whose variants failed (as_written) until a prepare asks again (retry), and variants
  // removed for good.
  const failed = new Set(failing)
  const removed = new Set()
  // The slots the server has read, by their words: 'working' while it reads one, then 'read'.
  const reads = new Map()
  await page.route('**/*', async route => {
    const url = route.request().url()
    const body = route.request().method() === 'POST' ? route.request().postDataJSON() : null
    const json = data => route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) })
    if (url.endsWith('/prompt-programs/suggest')) {
      calls.suggest.push(body)
      // As suggest.py answers: the young man while he isn't a slot, a face after him and a
      // camera at the end, each while its slot isn't in the prompt.
      const p = body.prompt
      const i = p.indexOf('young man')
      const slotted = p[i - 1] === '<'
      const phrases = i < 0 || slotted ? [] : [{ from: i, to: i + 9, text: 'young man', kind: 'person', way: 'detail', mode: 'kind' }]
      const adds = []
      if (i >= 0 && !p.includes('<face>')) adds.push({ key: 'face', label: 'Face', at: i + 9 + (slotted ? 1 : 0), text: ' with <face>' })
      if (!p.includes('<camera>')) adds.push({ key: 'camera', label: 'Camera', at: p.trimEnd().length, text: ', <camera>' })
      return json({ phrases, adds })
    }
    if (url.endsWith('/prompt-programs/suggest-kind')) { calls.kind.push(body); if (kindFails.includes(body.prompt.slice(body.start, body.end))) return route.fulfill({ status: 500, body: '{}' }); return json({ kind: KINDS[body.prompt.slice(body.start, body.end)] ?? '' }) }
    if (url.endsWith('/prompt-programs/remove-variant')) {
      calls.remove.push(body)
      removed.add(body.text)
      return json({ removed: true })
    }
    if (url.endsWith('/prompt-programs/unremove-variant')) {
      calls.unremove.push(body)
      removed.delete(body.text)
      return json({ restored: true })
    }
    if (url.endsWith('/prompt-programs/prepare')) {
      calls.prepare.push(body)
      if (body.retry) failed.clear()
      const read = readSlots(body.prompt, body.choices)
      if (!read.key) return json({ key: null, slots: [], choices: [] })
      // As public() says which part of the program shown (`key`) each one is: the same words in
      // the same place `was` it, other words there are it `edited` (a stand-in for match_marks
      // and edited_marks: slots by their order, the same number of them).
      const shown = body.key && body.key !== read.key ? readSlots(body.key.slice(2).split('|').map(w => `<${w}>`).join(' ')).slots : null
      if (shown?.length === read.slots.length) {
        read.from = body.key
        read.slots = read.slots.map((sl, i) => ({ ...sl, ...(shown[i].words === sl.words ? { was: shown[i].id } : { edited: shown[i].id }) }))
      }
      // As slots.prepare answers: at once, every slot from the parse, each `reading` until it
      // is read (a slot read for an earlier prompt is read here too). Only a prepare that isn't
      // cache-only starts reading, in the background (`working`) for 700 ms.
      if (!body.cache_only) for (const sl of read.slots) if (!reads.has(sl.words)) {
        reads.set(sl.words, 'working')
        setTimeout(() => reads.set(sl.words, 'read'), 700)
      }
      const done = new Set(read.slots.filter(sl => reads.get(sl.words) === 'read').map(sl => sl.id))
      if (done.size < read.slots.length) {
        const slots = read.slots.map(sl => done.has(sl.id) ? { ...sl, state: 'ready' }
          : { id: sl.id, n: sl.n, kind: 'free', label: sl.words, words: sl.words, span: sl.span, line: sl.line, state: 'reading',
              ...(sl.was ? { was: sl.was } : {}), ...(sl.edited ? { edited: sl.edited } : {}) })
        const choices = read.choices
        return json({ key: read.key, slots, choices, reading: true, working: read.slots.some(sl => reads.get(sl.words) === 'working'), ...(read.from ? { from: read.from } : {}) })
      }
      return json({ ...read, slots: read.slots.map(s => ({ ...s, state: failed.has(s.words) ? 'as_written' : 'ready' })), reading: false, working: false, example: 'A dorm room with a 24-year-old Korean man', seconds: 0.7,
        ...(body.include_program ? { seeds: { young_man: { banks: [{ role: 'descent', narrowed: ['Irish'] }] } }, example: 'Dorm room with a 21-year-old man', readings: { slots: [{ n: 1, kind: 'person', label: 'Young man' }] } } : {}) })
    }
    if (url.endsWith('/prompt-programs/pools')) {
      calls.pools.push(body)
      const read = readSlots(body.prompt)
      return json({ choices: Object.fromEntries(read.slots.map((sl) => {
        const variants = failed.has(sl.words) ? [] : variantsOf(sl.id, sl.words).filter(v => !removed.has(v.text))
        return [sl.id, { kind: 'variants', state: failed.has(sl.words) ? 'as_written' : 'ready', more: false, variants, options: variants.map(v => v.text), chosen: body.choices?.[sl.id] || null, ...(sl.kind === 'person' && (age || descent) ? { person: { ...(age ? { age } : {}), ...(descent ? { descent } : {}) } } : {}) }]
      })), more: [] })
    }
    if (url.endsWith('/prompt-programs/preview')) return json({ prompt: 'A dorm room with a 21-year-old Irish man with a buzz cut', draws: [{ id: 'young_man', value: MEN[1] }] })
    if (url.endsWith('/api/generate')) return json(body)
    if (url.includes('/api/')) return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' })
    return route.fulfill({ contentType: 'text/html', body: `<html data-theme="${theme}" class="${theme}"><head><meta name="viewport" content="width=device-width, initial-scale=1"></head><body class="bg-app"><script>window.START = ${JSON.stringify(start)}; window.DEV = ${dev}; window.RUN = ${JSON.stringify(run)}</script><div id="app"></div></body></html>` })
  })
  await page.goto('http://fluent-story.test/')
  if (css) await page.addStyleTag({ content: String(css.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.locator('.cm-content').waitFor()
  t.after(() => assert.deepEqual(errors, []))
  const shot = async file => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${file}.png` }) }
  const card = page.locator('[data-picker-body]')
  const lines = page.locator('[data-slot-list]')
  const mark = n => page.locator(`[data-slot-n="${n}"]`)
  return { page, calls, shot, card, lines, mark, editor: page.locator('.cm-content') }
}

const text = page => page.evaluate(() => window.text())

async function story(t, opts = {}) {
  const tag = opts.tag || 'desktop-dark'
  const { page, calls, shot, card, lines, mark, editor } = await open(t, opts)
  const tap = opts.mobile ? (l => l.tap()) : (l => l.click())

  // A plain prompt: Suggest underlines what could vary and offers what is absent.
  await editor.click()
  await page.keyboard.type('dorm room with a young man')
  await expect(page.locator('.cm-could-vary')).toHaveText('young man', { timeout: 4000 })
  await expect(page.locator('[data-slot-add]')).toHaveText(['Face', 'Camera'])
  await expect(page.locator('[data-slot-adds] button')).toHaveText(['Face', 'Camera'])
  assert.equal(calls.suggest.at(-1).prompt, 'dorm room with a young man')
  assert.equal(calls.suggest.at(-1).project_id, 7)
  // Nothing varies yet: no rows.
  await expect(lines.locator('[data-row]')).toHaveCount(0)
  await expect(page.locator('[data-program-choices]')).toHaveCount(0)
  await shot(`${tag}-1-underlined`)

  // Add Detail wraps it and its row opens while the slot is read, then fills.
  await page.locator('.cm-could-vary').click()
  await tap(page.locator('[data-slot-offer] [data-way="detail"]'))
  await expect.poll(() => text(page)).toBe('dorm room with a <young man>')
  await shot(`${tag}-2-writing`)
  await expect(card.locator(`[data-variant="${MEN[0]}"]`)).toBeVisible({ timeout: 4000 })
  // Open and varying, its header says how many options; nothing is ticked, and there is no
  // "Any" row or count line in the picker.
  await expect(page.locator('[data-row="young_man"] [data-value]')).toHaveText('3 options')
  await expect(card.locator('[aria-pressed="true"]')).toHaveCount(0)
  await expect(card.locator('[data-any], [data-count], [data-keep-words]')).toHaveCount(0)
  await expect(card.locator('[data-more]')).toHaveText('More')
  // One header: the open row holds its words, its way (Add Detail: it made the slot), the
  // count, Remove and the chevron, in that order; the picker has no head of its own.
  const head = page.locator('[data-row="young_man"]')
  await expect(page.locator('[data-slot-head]')).toHaveCount(0)
  await expect(card.locator('[data-slot-way], [data-remove-slot]')).toHaveCount(0)
  await expect(head.locator('[data-slot-way]')).toHaveAttribute('data-way', 'detail')
  await expect(head.locator('[data-slot-way]')).toHaveAttribute('aria-label', 'Add Detail')
  await expect(head.locator('[data-remove-slot]')).toHaveAttribute('aria-label', 'Remove')
  await expect(head.locator('[data-remove-slot]')).toBeVisible()
  const order = await head.evaluate(row => ['[data-words]', '[data-slot-way]', '[data-value]', '[data-remove-slot]', ':scope > :last-child > svg']
    .map(q => { const e = row.querySelector(q); if (!e) throw new Error(`no ${q} in ${row.outerHTML.slice(0, 600)}`); const r = e.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top + r.height / 2)] }))
  for (let i = 1; i < order.length; i++) assert.ok(order[i][0] > order[i - 1][0], `header order at ${i}: ${JSON.stringify(order)}`)
  const rowBox = await head.boundingBox()
  for (const [, y] of order) assert.ok(y > rowBox.y && y < rowBox.y + rowBox.height, 'every part on the one row')
  // The way is no click target for collapsing the row.
  await tap(head.locator('[data-slot-way]'))
  await expect(page.locator('[data-slot-way-menu]')).toHaveCount(1)
  await expect(card).toHaveCount(1)
  await page.keyboard.press('Escape')
  await expect(page.locator('[data-slot-way-menu]')).toHaveCount(0)
  await expect(card).toHaveCount(1)
  await shot(`${tag}-3-picker`)

  // Pin a variant: the slot fills, and its row says what it is, and how many of the pool.
  await tap(card.locator(`[data-variant="${MEN[1]}"]`))
  await expect(page.locator('[data-row="young_man"]')).toContainText(MEN[1])
  await expect(page.locator('[data-row="young_man"] [data-of]')).toContainText('1 of 3')
  await expect(mark(1)).toHaveAttribute('data-slot-look', 'restricted')
  await shot(`${tag}-4-chosen`)
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)

  // + Camera writes the camera in as a slot and opens it; its chip goes.
  await tap(page.locator('[data-slot-add="camera"]'))
  await expect.poll(() => text(page)).toBe(CAMERA)
  await expect(page.locator('[data-slot-add]')).toHaveText(['Face'])
  await expect(card.locator('[data-variant="a camera"]')).toBeVisible({ timeout: 4000 })
  await expect(page.locator('[data-row-wrap="camera"][data-open]')).toHaveCount(1)
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)

  // The light typed as a slot opens from its mark.
  await editor.click()
  await page.keyboard.press('ControlOrMeta+End')
  await page.keyboard.type(', lit by <light>')
  await expect.poll(() => text(page)).toBe(`${CAMERA}, lit by <light>`)
  await tap(mark(3))
  await expect(card.locator(`[data-variant="${LIGHTS[0]}"]`)).toBeVisible({ timeout: 4000 })
  await expect(page.locator('[data-row-wrap="light"][data-open]')).toHaveCount(1)
  await shot(`${tag}-5-light`)

  // A click ticks one and is where a range starts; shift-click sets every one from there the
  // way that one was left; ctrl- or cmd-click ticks or unticks one too (desktop).
  const light = t => card.locator(`[data-variant="${t}"]`)
  const lightState = () => page.evaluate(() => window.options().programChoices?.light ?? null)
  await tap(light(LIGHTS[0]))
  if (!opts.mobile) {
    await light(LIGHTS[2]).click({ modifiers: ['Shift'] })
    await expect.poll(lightState).toEqual({ values: LIGHTS })
    await expect(page.locator('[data-row="light"] [data-of]')).toContainText('3 of 3')
    await light(LIGHTS[1]).click({ modifiers: ['ControlOrMeta'] })
    await expect.poll(lightState).toEqual({ values: [LIGHTS[0], LIGHTS[2]] })
    await light(LIGHTS[2]).click({ modifiers: ['Shift'] })
    await expect.poll(lightState).toEqual({ values: [LIGHTS[0]] })
    // A shift-click selects no text.
    assert.equal(await page.evaluate(() => String(window.getSelection())), '')
  }
  await expect.poll(lightState).toEqual({ values: [LIGHTS[0]] })
  await expect(mark(3)).toHaveAttribute('data-slot-look', 'restricted')
  await shot(`${tag}-6-range`)

  // A row opened from the slot in the text closes on Esc, though focus stays in the prompt.
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)
  await mark(1).click()
  await expect(page.locator('[data-row-wrap="young_man"][data-open]')).toHaveCount(1)
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)

  // Detail level High from the Fluent menu.
  await tap(page.locator('[data-fluent-chip]'))
  const menu = page.locator('[data-fluent-menu]')
  await expect(menu.locator('[data-detail-line]')).toContainText('Adds a little')
  await tap(menu.getByRole('radio', { name: 'High' }))
  await expect(menu.locator('[data-detail-line]')).toContainText('Adds a lot')
  await shot(`${tag}-7-menu`)
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)

  // Generate carries the choices and the level.
  await tap(page.locator('[data-generate]'))
  await expect.poll(() => page.evaluate(() => window.sent.length)).toBe(1)
  const [body] = await page.evaluate(() => window.sent)
  assert.equal(body.parameters.prompt, `${CAMERA}, lit by <light>`)
  assert.deepEqual(body.promptOptions.program, { enabled: true, choices: { young_man: { values: [MEN[1]] }, light: { values: [LIGHTS[0]] } } })
  assert.equal(body.promptOptions.autoImprove.enabled, true)
  assert.equal(body.promptOptions.autoImprove.level, 'expand')
  return { page, calls }
}

test('the main story, desktop dark', async t => { await story(t) })
test('the main story, desktop light', async t => { await story(t, { theme: 'light', tag: 'desktop-light' }) })
test('the main story, phone dark', async t => { await story(t, { width: 390, height: 844, mobile: true, tag: 'phone-dark' }) })
test('the main story, phone light', async t => { await story(t, { width: 390, height: 844, mobile: true, theme: 'light', tag: 'phone-light' }) })

// Typing is never read mid-phrase: while the user types, nothing is looked up or read and the
// slot at the caret doesn't show as being written. The prompt is read once they pause in the
// box, leave it, leave the slot, or generate, and only once.
const looks = page => page.evaluate(() => [...document.querySelectorAll('[data-slot-look]')].map(el => el.dataset.slotLook))
// Types like a person (a key every 120 ms), noting how the slots look after each key.
async function typeSlowly(page, keys) {
  const seen = []
  for (const k of keys) {
    await page.keyboard.type(k)
    await page.waitForTimeout(120)
    seen.push(...await looks(page))
  }
  return seen
}
async function typeSlot(t) {
  const o = await open(t)
  await o.editor.click()
  const seen = await typeSlowly(o.page, 'a <young man>')
  await expect.poll(() => text(o.page)).toBe('a <young man>')
  // Nothing was looked up or read while typing, and the slot never looked as if being written.
  assert.ok(!seen.includes('writing'), `looks while typing: ${seen}`)
  await expect(o.mark(1)).toHaveAttribute('data-slot-look', 'varying')
  assert.deepEqual(o.calls.prepare, [])
  return o
}
const reads = calls => calls.prepare.filter(b => !b.cache_only).map(b => b.prompt)
async function filledIn({ mark, calls }) {
  await expect(mark(1)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  assert.deepEqual(reads(calls), ['a <young man>'])
}

test('the row’s way menu: Add Variety sticks on a slot read as one thing, Add Detail goes back, a kind is rewritten', async t => {
  const start = 'a woman with a <short bob> by the <Eiffel Tower> and the <Mona Lisa>'
  const { page, calls, shot, card, mark, editor } = await open(t, { start })
  const way = page.locator('[data-row-wrap][data-open] [data-slot-way]')
  const menu = page.locator('[data-slot-way-menu]')
  const item = w => menu.locator(`[data-way-item="${w}"]`)
  const modeSent = id => () => calls.prepare.at(-1)?.choices?.[id]?.mode ?? null

  // A named thing reads as one: Add Detail, and Add Variety varies it by mode.
  await mark(2).click()
  await expect(card.locator(`[data-variant="a Eiffel Tower"]`)).toBeVisible({ timeout: 4000 })
  await expect(page.locator('[data-slot-head]')).toHaveCount(0)
  await expect(way).toHaveAttribute('data-way', 'detail')
  await way.click()
  await expect(menu.locator('[role="menuitemradio"]')).toHaveText(['Add Detail', 'Add Variety'])
  await expect(menu.locator('[aria-checked="true"]')).toHaveText('Add Detail')
  await expect(item('any')).toBeEnabled()
  // Every slot's wider kind is asked as it appears, once; the Eiffel Tower has none (the
  // stand-in says ""), but as a named thing its row still offers Add Variety.
  assert.deepEqual(calls.kind.map(c => c.prompt.slice(c.start, c.end)).sort(), ['Eiffel Tower', 'Mona Lisa', 'short bob'])
  await shot('picker-way-menu')
  // Escape closes the menu, not the picker.
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)
  await expect(card).toHaveCount(1)
  await way.click()
  await item('any').click()
  await expect(menu).toHaveCount(0)
  await expect.poll(modeSent('Eiffel_Tower'), { timeout: 4000 }).toBe('kind')
  await expect(way).toHaveAttribute('data-way', 'any')
  await way.click()
  await expect(menu.locator('[aria-checked="true"]')).toHaveText('Add Variety')
  // Add Detail clears the user's mode: back to the reader's reading.
  await item('detail').click()
  await expect.poll(modeSent('Eiffel_Tower'), { timeout: 4000 }).toBe(null)
  await expect(way).toHaveAttribute('data-way', 'detail')
  assert.equal(await text(page), start, 'switching by mode leaves the words')

  // Read as one, but read again in 'kind' with no kind_of (as a person is): Add Variety sticks,
  // checked, after the read; Add Detail stays enabled and takes it back.
  await mark(3).click()
  await expect(card.locator('[data-variant="a Mona Lisa"]')).toBeVisible({ timeout: 4000 })
  await page.waitForTimeout(500)   // the opened row scrolls into view, which closes a menu
  await expect(way).toHaveAttribute('data-way', 'detail')
  await way.click()
  await item('any').click()
  await expect.poll(modeSent('Mona_Lisa'), { timeout: 4000 }).toBe('kind')
  await expect(mark(3)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await page.waitForTimeout(300)
  await expect(way).toHaveAttribute('data-way', 'any')
  await way.click()
  await expect(menu.locator('[aria-checked="true"]')).toHaveText('Add Variety')
  await expect(item('detail')).toBeEnabled()
  await item('detail').click()
  await expect.poll(modeSent('Mona_Lisa'), { timeout: 4000 }).toBe(null)
  await expect(way).toHaveAttribute('data-way', 'detail')

  // Words that read as a kind: Add Detail; Add Variety writes their kind in their place, one
  // undo step, and the new slot opens.
  await mark(1).click()
  await expect(page.locator('[data-row-wrap="short_bob"][data-open]')).toHaveCount(1, { timeout: 4000 })
  await expect(way).toHaveAttribute('data-way', 'detail')
  await way.click()
  await expect(menu.locator('[aria-checked="true"]')).toHaveText('Add Detail')
  await expect(item('any')).toBeEnabled({ timeout: 4000 })
  await item('any').click()
  await expect.poll(() => text(page)).toBe('a woman with a <hairstyle> by the <Eiffel Tower> and the <Mona Lisa>')
  await expect(page.locator('[data-row-wrap="hairstyle"][data-open]')).toHaveCount(1, { timeout: 4000 })
  await editor.focus()
  await page.keyboard.press('ControlOrMeta+z')
  await expect.poll(() => text(page)).toBe(start)
})

test('Add Variety on a person rewrites it as its kind; a slot with nothing wider has no way control', async t => {
  const { page, calls, card, mark, editor, shot } = await open(t, { start: 'a <young man> on a <porch>' })
  const way = page.locator('[data-row-wrap][data-open] [data-slot-way]')
  const menu = page.locator('[data-slot-way-menu]')
  const item = w => menu.locator(`[data-way-item="${w}"]`)
  const asked = () => calls.kind.map(c => c.prompt.slice(c.start, c.end))

  // Both slots' kinds are asked as they appear, before any row opens.
  await expect.poll(asked, { timeout: 4000 }).toEqual(['young man', 'porch'])
  await mark(1).click()
  await expect(card.locator(`[data-variant="${MEN[0]}"]`)).toBeVisible({ timeout: 4000 })
  await way.click()
  await expect(menu.locator('[aria-checked="true"]')).toHaveText('Add Detail')
  await expect(item('detail')).toBeEnabled()
  await expect(item('any')).toBeEnabled()
  await expect(menu.locator('button:disabled')).toHaveCount(0)
  await shot('way-menu-wider-kind')
  await item('any').click()
  await expect.poll(() => text(page)).toBe('a <person> on a <porch>')
  await expect(page.locator('[data-row-wrap="person"][data-open]')).toHaveCount(1, { timeout: 4000 })
  assert.equal(calls.prepare.at(-1)?.choices?.person?.mode ?? null, null, 'a rewrite stores no mode')

  // Nothing wider than these words: no way control at all (Add Detail is what every slot
  // does); Remove is still there.
  await mark(2).click()
  await expect(card.locator('[data-variant="a porch"]')).toBeVisible({ timeout: 4000 })
  await page.waitForTimeout(300)
  await expect(page.locator('[data-row-wrap="porch"][data-open]')).toHaveCount(1)
  await expect(way).toHaveCount(0)
  await expect(page.locator('[data-row-wrap][data-open] [data-remove-slot]')).toBeVisible()
  await shot('row-no-way')

  // Wait for the rewritten <person> slot's initial kind lookup (deferred until reading finishes),
  // then verify an edit elsewhere in the prompt asks no kind again for unchanged slots.
  await expect.poll(asked, { timeout: 4000 }).toEqual(['young man', 'porch', 'person'])
  const n = calls.kind.length
  await editor.focus()
  await page.keyboard.press('ControlOrMeta+End')
  await page.keyboard.type(' at dusk')
  await page.waitForTimeout(1500)
  assert.equal(calls.kind.length, n, JSON.stringify(asked()))
})

test('a kind that couldn\u2019t be asked is asked again only when a row opens, never in a loop', async t => {
  const { page, calls, mark, card } = await open(t, { start: 'a <young man> on a <porch>', kindFails: ['porch'] })
  const porch = () => calls.kind.filter(c => c.prompt.slice(c.start, c.end) === 'porch').length
  await expect.poll(porch, { timeout: 4000 }).toBe(1)
  await page.waitForTimeout(800)
  assert.equal(porch(), 1)
  await mark(2).click()
  await expect(card.locator('[data-variant="a porch"]')).toBeVisible({ timeout: 4000 })
  await expect.poll(porch).toBeGreaterThan(1)
  const n = porch()
  await page.waitForTimeout(800)
  assert.ok(porch() <= n + 1, `asked ${porch()} times`)
  await expect(page.locator('[data-row-wrap][data-open] [data-slot-way]')).toHaveCount(0)
})

test('a slot typed is read once the user pauses in the prompt', async t => {
  const o = await typeSlot(t)
  // Not yet: a breath mid-phrase isn't a pause.
  await o.page.waitForTimeout(900)
  assert.deepEqual(o.calls.prepare, [])
  await expect(o.mark(1)).toHaveAttribute('data-slot-look', 'varying')
  await expect.poll(() => reads(o.calls), { timeout: 1500 }).toEqual(['a <young man>'])
  assert.ok(await o.page.evaluate(() => document.querySelector('[data-prompt-editor]').contains(document.activeElement)))
  await filledIn(o)
  await o.page.waitForTimeout(1600)
  assert.deepEqual(reads(o.calls), ['a <young man>'])
})

test('a slot typed is read when the user leaves the prompt', async t => {
  const o = await typeSlot(t)
  await o.page.mouse.click(880, 740)
  await expect.poll(() => reads(o.calls), { timeout: 500 }).toEqual(['a <young man>'])
  await filledIn(o)
})

test('a slot typed is read when the user generates at once', async t => {
  const o = await typeSlot(t)
  await o.page.evaluate(() => window.generate())
  await expect.poll(() => reads(o.calls), { timeout: 500 }).toEqual(['a <young man>'])
  await expect.poll(() => o.page.evaluate(() => window.sent.length)).toBe(1)
  await filledIn(o)
  await o.page.waitForTimeout(1600)
  assert.deepEqual(reads(o.calls), ['a <young man>'])
})

test('a slot typed is read as soon as the user types on past it', async t => {
  const o = await typeSlot(t)
  await typeSlowly(o.page, ',')
  assert.deepEqual(reads(o.calls), ['a <young man>,'])
  // It's being read now, so it says so; typing on reads nothing more until a pause.
  await typeSlowly(o.page, ' in a dorm')
  assert.deepEqual(reads(o.calls), ['a <young man>,'])
  await expect.poll(() => reads(o.calls), { timeout: 2500 }).toEqual(['a <young man>,', 'a <young man>, in a dorm'])
  await expect(o.mark(1)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
})

test('editing the words of a slot already read waits for a pause, and its row stays put', async t => {
  const { page, calls, mark, editor } = await open(t, { start: 'a <young man> by a <window>' })
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await expect(mark(1)).toHaveAttribute('data-slot-look', 'varying')
  // Click into the first slot (its row opens) and put the caret after its `<`.
  await mark(1).click()
  await expect(page.locator('[data-row-wrap="young_man"][data-open]')).toHaveCount(1)
  await editor.press('Home')
  await editor.press('ArrowRight')
  await editor.press('ArrowRight')
  await editor.press('ArrowRight')
  await page.waitForTimeout(600)
  const before = calls.prepare.length
  const seen = await typeSlowly(page, 'tall ')
  assert.equal(await text(page), 'a <tall young man> by a <window>')
  assert.ok(!seen.includes('writing'), `looks while typing: ${seen}`)
  assert.deepEqual(calls.prepare.slice(before), [], 'nothing looked up or read per key')
  // Its open row doesn't read it early either.
  await page.waitForTimeout(900)
  assert.deepEqual(calls.prepare.slice(before), [])
  await expect.poll(() => reads(calls).slice(-1), { timeout: 2500 }).toEqual(['a <tall young man> by a <window>'])
  await page.waitForTimeout(1600)
  assert.equal(reads(calls).filter(p => p.includes('tall')).length, 1)
  // The slot not touched kept its look throughout.
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying')
})

test('the developer view shows the slot reading, the seeds and one draw', async t => {
  const { page, card } = await open(t, { start: 'dorm room with a <young man>', dev: true })
  await expect(page.locator('[data-slot-n="1"]')).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await expect(card).toHaveCount(0)
  await page.locator('[data-fluent-chip]').click()
  await page.getByRole('button', { name: 'Show readings' }).click()
  const dialog = page.locator('[data-program-debug]')
  await expect(dialog).toContainText('"young_man"')
  await expect(dialog.locator('[data-reading]')).toContainText('"kind": "person"')
  await expect(dialog.locator('[data-seeds]')).toContainText('Dorm room with a 21-year-old man')
  await expect(dialog).toContainText('A dorm room with a 21-year-old Irish man')
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/dev-dialog.png` })
})

test('a slot that couldn’t be varied says so quietly and tries again; a variant can be removed for good', async t => {
  const { page, calls, card, shot } = await open(t, { start: 'dorm room with a <young man>, lit by <light>', failing: ['light'] })
  const row = id => page.locator(`[data-row="${id}"]`)
  await expect(row('light').locator('[data-failed]')).toContainText('Couldn’t vary this', { timeout: 4000 })
  await expect(row('light')).toContainText('“light”')
  await expect(row('young_man').locator('[data-failed]')).toHaveCount(0)
  await row('light').click()
  await expect(card.locator('[data-failed]')).toHaveText('Couldn’t vary this part')
  await expect(card.locator('[data-more]')).toHaveCount(0)
  await shot('failed-slot')
  await card.locator('[data-retry]').click()
  await expect.poll(() => calls.prepare.some(b => b.retry === true)).toBe(true)
  await expect(card.locator(`[data-variant="${LIGHTS[0]}"]`)).toBeVisible({ timeout: 4000 })
  await expect(row('light').locator('[data-failed]')).toHaveCount(0)

  // Pin a variant, then remove it: gone from the picker, unpinned, never asked for again.
  await row('young_man').click()
  await card.locator(`[data-variant="${MEN[1]}"]`).click()
  await expect.poll(() => page.evaluate(() => window.options().programChoices?.young_man ?? null)).toEqual({ values: [MEN[1]] })
  await card.locator(`[data-variant="${MEN[1]}"]`).hover()
  await shot('remove-variant-hover')
  await card.locator(`[data-remove-variant="${MEN[1]}"]`).click()
  await expect(card.locator(`[data-variant="${MEN[1]}"]`)).toHaveCount(0)
  await expect.poll(() => page.evaluate(() => window.options().programChoices?.young_man ?? null)).toBe(null)
  assert.equal(calls.remove.length, 1)
  assert.equal(calls.remove[0].choice_id, 'young_man')
  assert.equal(calls.remove[0].text, MEN[1])
  await expect(card.locator('[data-variant]')).toHaveCount(2)
})

test('the developer view of a prompt with nothing that varies says so', async t => {
  const { page } = await open(t, { start: 'a lighthouse at dusk', dev: true })
  await page.waitForTimeout(600)
  await page.locator('[data-fluent-chip]').click()
  await page.getByRole('button', { name: 'Show readings' }).click()
  await expect(page.locator('[data-program-debug]')).toContainText('Nothing in this prompt varies')
})

test('search opens in the foot: Select all the matches, then Deselect all; Clear goes back to any', async t => {
  const { page, card, mark, shot } = await open(t, { start: 'dorm room, lit by <light>' })
  await expect(mark(1)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  const row = page.locator('[data-row="light"]')
  // Closed or open with nothing picked, it reads how many options it has.
  await expect(row.locator('[data-value]')).toHaveText('3 options')
  await row.click()
  await expect(row.locator('[data-value]')).toHaveText('3 options')
  const state = () => page.evaluate(() => window.options().programChoices?.light ?? null)
  await card.locator('[data-search-open]').click()
  await expect(card.locator('[data-search] input')).toBeFocused()
  await page.keyboard.type('light')
  await expect(card.locator('[data-variant]')).toHaveText([LIGHTS[1], LIGHTS[2]])
  await expect(card.locator('[data-select-matches]')).toHaveText('Select all 2')
  await card.locator('[data-select-matches]').click()
  await expect.poll(state).toEqual({ values: [LIGHTS[1], LIGHTS[2]] })
  await expect(card.locator('[data-select-matches]')).toHaveText('Deselect all 2')
  await shot('search-select-all')
  await card.locator('[data-select-matches]').click()
  await expect.poll(state).toBe(null)
  // Clear in the open header goes back to any.
  await card.locator(`[data-variant="${LIGHTS[1]}"]`).click()
  await expect(row.locator('[data-of]')).toContainText('1 of 3')
  await row.locator('[data-clear]').click()
  await expect.poll(state).toBe(null)
  await expect(row.locator('[data-value]')).toHaveText('3 options')
  // Esc leaves the search, then closes the row.
  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)
  await expect(row.locator('[data-value]')).toHaveText('3 options')
})

const RUN = { key: 'k0', version: 'slots-1', draws: [
  { id: 'young_man', value: 'a 28-year-old young man of Irish descent with a side part', about: 'young man', seeds: { age: '28-year-old', gender: 'man', descent: 'Irish' } },
  { id: 'light', value: 'soft lamplight', about: 'light' },
  { id: 'scarf', value: 'a red scarf', about: 'scarf', label: 'Scarf' },
] }

test('Use from an image adds what it drew to the part, once; a person’s strokes each; Undo', async t => {
  const { page, mark, shot } = await open(t, { start: 'dorm room with a <young man>, lit by <light>', run: RUN })
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  const tiles = page.locator('[data-results] .job-tile')
  await expect(tiles).toHaveCount(2)
  await expect(tiles.nth(1).locator('[data-use-button]')).toHaveCount(0)
  // Fluent's mark sits in the strip under the image, beside Remix, always visible.
  const use = tiles.nth(0).locator('[data-use-button]')
  await expect(use).toHaveAttribute('aria-label', 'Use in your prompt')
  await expect(use).toBeVisible()
  await use.click()
  const list = page.locator('[data-use-list]')
  await expect(list).toContainText('Use in your prompt')
  await expect(list.locator('[data-use-part]')).toHaveCount(2)
  await expect(list.locator('[data-use-gone="scarf"]')).toHaveText(/Not in your prompt now/)
  await expect(list.locator('[data-use-facets="young_man"]')).toHaveText(/or use him:\s*age 28\s*·\s*man\s*·\s*Irish/)
  const state = () => page.evaluate(() => window.options().programChoices ?? {})
  // Light: added soft lamplight. The row flashes and reads it; the toast offers Undo.
  await list.locator('[data-use-part="light"]').click()
  await expect.poll(state).toEqual({ light: { values: ['soft lamplight'] } })
  await expect(page.locator('[data-row-wrap="light"][data-flash]')).toHaveCount(1)
  await expect(page.locator('[data-row="light"]')).toContainText('soft lamplight')
  const toast = page.getByText('Light: added soft lamplight')
  await expect(toast).toBeVisible()
  await shot('use-from-image')
  // The same again changes nothing.
  await list.locator('[data-use-part="light"]').click()
  await expect.poll(state).toEqual({ light: { values: ['soft lamplight'] } })
  // A person's age, as a year, adds to what is there.
  await list.locator('[data-use-facets="young_man"] [data-use-facet="age"]').click()
  await expect.poll(state).toEqual({ light: { values: ['soft lamplight'] }, young_man: { seeds: { age: { years: [28] } } } })
  await list.locator('[data-use-facets="young_man"] [data-use-facet="descent"]').click()
  await expect.poll(state).toEqual({ light: { values: ['soft lamplight'] }, young_man: { seeds: { age: { years: [28] }, descent: { values: ['Irish'] } } } })
  // Undo of the age takes back only the age: the descent used after it stays.
  await page.locator('div.pointer-events-auto').filter({ hasText: 'Young man: added age 28' }).getByRole('button', { name: 'Undo' }).click()
  await expect.poll(state).toEqual({ light: { values: ['soft lamplight'] }, young_man: { seeds: { descent: { values: ['Irish'] } } } })
  // The menu on the image offers it too, and only for images made from slots.
  assert.deepEqual(await page.evaluate(() => window.menuActions(5)), ['Use in your prompt'])
  assert.deepEqual(await page.evaluate(() => window.menuActions(6)), [])
  await page.keyboard.press('Escape')
  await expect(list).toHaveCount(0)
})

test('Use from an image after the prompt changed: the parts it lost are not in it now', async t => {
  const { page, mark } = await open(t, { start: 'dorm room with a <young man>, lit by <warm light>', run: RUN })
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await page.locator('[data-results] .job-tile').nth(0).hover()
  await page.locator('[data-results] .job-tile').nth(0).locator('[data-use-button]').click()
  const list = page.locator('[data-use-list]')
  await expect(list.locator('[data-use-part]')).toHaveCount(1)
  await expect(list.locator('[data-use-gone]')).toHaveCount(2)
})

test('Use from an image: Drop removes a bad option with inline + toast Undo and restores prior pins', async t => {
  const runWithPool = {
    key: 'k0', version: 'slots-3',
    draws: [
      { id: 'young_man', value: MEN[1], about: 'young man', pool: 'pool_ym', seeds: { age: '28-year-old', gender: 'man', descent: 'Irish' } },
      { id: 'light', value: LIGHTS[0], about: 'light', pool: 'pool_light' },
    ],
  }
  const { page, calls, mark } = await open(t, { start: 'dorm room with a <young man>, lit by <light>', run: runWithPool })
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await page.locator('[data-results] .job-tile').nth(0).hover()
  await page.locator('[data-results] .job-tile').nth(0).locator('[data-use-button]').click()
  const list = page.locator('[data-use-list]')
  const state = () => page.evaluate(() => window.options().programChoices ?? {})

  // Pin light first so we also verify Drop unpins it and Undo restores the pin.
  await list.locator('[data-use-part="light"]').click()
  await expect.poll(state).toEqual({ light: { values: [LIGHTS[0]] } })

  // Hover row and click Drop on light.
  await list.locator('[data-use-row="light"]').hover()
  await list.locator('[data-drop-part="light"]').click()
  await expect.poll(() => calls.remove.length).toBe(1)
  assert.equal(calls.remove[0].choice_id, 'light')
  assert.equal(calls.remove[0].text, LIGHTS[0])
  assert.equal(calls.remove[0].pool_key, 'pool_light')
  await expect(list.locator('[data-use-row="light"][data-dropped]')).toHaveCount(1)
  await expect(list.locator('[data-undo-drop="light"]')).toBeVisible()
  await expect.poll(state).toEqual({})

  // Inline Undo restores both the pool variant and the prior pin.
  await list.locator('[data-undo-drop="light"]').click()
  await expect.poll(() => calls.unremove.length).toBe(1)
  assert.equal(calls.unremove[0].choice_id, 'light')
  assert.equal(calls.unremove[0].text, LIGHTS[0])
  assert.equal(calls.unremove[0].pool_key, 'pool_light')
  await expect(list.locator('[data-use-row="light"][data-dropped]')).toHaveCount(0)
  await expect.poll(state).toEqual({ light: { values: [LIGHTS[0]] } })

  // Dropping a person hides its facets; closing the popover and clicking toast Undo still restores it.
  await expect(list.locator('[data-use-facets="young_man"]')).toBeVisible()
  await list.locator('[data-use-row="young_man"]').hover()
  await list.locator('[data-drop-part="young_man"]').click()
  await expect.poll(() => calls.remove.length).toBe(2)
  await expect(list.locator('[data-use-facets="young_man"]')).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(list).toHaveCount(0)
  await page.locator('div.pointer-events-auto').filter({ hasText: `Young man: dropped ${MEN[1]}` }).getByRole('button', { name: 'Undo' }).click()
  await expect.poll(() => calls.unremove.length).toBe(2)
  assert.equal(calls.unremove[1].choice_id, 'young_man')
  assert.equal(calls.unremove[1].text, MEN[1])
})

// Touch: on a phone each row and the + ideas are full-size targets (44px), and no two overlap.
const FOUR = 'dorm room with a <young man> and his <pet>, lit by <light>, at a <late-night diner on the edge of town>'
const MIN = 44

async function measure(locator) {
  return locator.evaluateAll(els => els.map(el => { const r = el.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height } }))
}
const overlaps = (a, b) => a.x < b.x + b.w - 0.5 && b.x < a.x + a.w - 0.5 && a.y < b.y + b.h - 0.5 && b.y < a.y + a.h - 0.5

for (const theme of ['dark', 'light']) {
  test(`on a phone, the rows and the + ideas are touch-sized, ${theme}`, async t => {
    const { page, card, lines, mark, shot } = await open(t, { width: 390, height: 844, mobile: true, theme, start: FOUR })
    await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
    await mark(2).tap()
    await card.locator('[data-variant="an old pet"]').tap()
    await shot(`phone-${theme}-picker`)
    await page.keyboard.press('Escape')
    await expect(card).toHaveCount(0)
    await expect(page.locator('[data-slot-add]')).toHaveText(['Face', 'Camera'], { timeout: 4000 })
    await shot(`phone-${theme}-rows`)
    const rows = await measure(lines.locator('[data-row]'))
    const adds = await measure(page.locator('[data-slot-adds] button'))
    assert.equal(rows.length, 4)
    for (const b of [...rows, ...adds]) assert.ok(b.w >= MIN && b.h >= MIN, `target ${b.w}x${b.h}`)
    for (const b of rows) assert.ok(b.x >= 0 && b.x + b.w <= 390, `on screen: ${JSON.stringify(b)}`)
    const all = [...rows, ...adds]
    for (let i = 0; i < all.length; i++) for (let j = i + 1; j < all.length; j++) {
      assert.ok(!overlaps(all[i], all[j]), `targets overlap: ${JSON.stringify(all[i])} ${JSON.stringify(all[j])}`)
    }
  })
}

test('on a desktop, rows stay compact', async t => {
  const { page, card, lines, mark } = await open(t, { start: FOUR })
  await expect(mark(2)).toHaveAttribute('data-slot-look', 'varying', { timeout: 4000 })
  await mark(2).click()
  await card.locator('[data-variant="an old pet"]').click()
  await page.keyboard.press('Escape')
  await expect(card).toHaveCount(0)
  for (const b of await measure(lines.locator('[data-row="pet"]'))) assert.ok(b.h <= 30, `desktop row ${b.h}px`)
  for (const b of await measure(page.locator('[data-slot-adds] button'))) assert.ok(b.h <= 28, `desktop chip ${b.h}px`)
})

// The prompt tips, opened from the Fluent menu: what you can type, slots first, in each way of sending.
async function openTips(page, way) {
  await page.locator('[data-fluent-chip]').click()
  const menu = page.locator('[data-fluent-menu]')
  if (way) await menu.getByRole('radio', { name: way }).click()
  await page.getByRole('button', { name: 'Prompt tips' }).click()
  const tips = page.locator('[data-prompt-tips]')
  await expect(tips).toBeVisible()
  return tips
}

for (const [label, opts] of [['desktop dark', {}], ['desktop light', { theme: 'light' }], ['phone dark', { width: 390, height: 844, mobile: true }], ['phone light', { width: 390, height: 844, mobile: true, theme: 'light' }]]) {
  test(`the prompt tips cover slots first, then what else you can type, ${label}`, async t => {
    const { page, shot } = await open(t, opts)
    const tips = await openTips(page)
    const sections = await tips.locator('section h4').allInnerTexts()
    assert.deepEqual(sections, ['Vary any part', 'Choose what it can be', 'Use from an image', 'Increase Detail', 'Lists', 'Saved wildcards and segments', 'Comment lines', 'Exact text'])
    const text = await tips.innerText()
    for (const s of ['Add Detail or Add Variety', 'press <', '+ Camera', 'Choose Use', 'Off', 'Medium', 'High'])
      assert.ok(text.includes(s), `tips mention ${s}`)
    await expect(tips.locator('[data-tip-example="slot"]')).toContainText('<young man>')
    // No mechanics, no old features, no em dashes.
    assert.doesNotMatch(text, /Try different|smart wildcard|LoRA|parameters|—/i)
    // Slots wear the editor's slot color, apart from lists and saved names.
    const color = sel => tips.locator(sel).first().evaluate(el => getComputedStyle(el).color)
    const slot = await color('[data-tip-example="slot"] [data-tone="slot"]')
    const list = await color('[data-tone="list"]')
    const named = await color('[data-tone="name"]')
    assert.notEqual(slot, list)
    assert.notEqual(slot, named)
    const editorSlot = await page.evaluate(() => {
      const probe = document.createElement('span'); probe.style.color = 'rgb(var(--color-selection-rgb))'; document.body.appendChild(probe)
      const c = getComputedStyle(probe).color; probe.remove(); return c
    })
    assert.equal(slot, editorSlot)
    // On screen, and scrolls rather than running off it.
    const box = await tips.boundingBox()
    const vp = page.viewportSize()
    assert.ok(box.x >= 0 && box.x + box.width <= vp.width && box.y >= 0 && box.y + box.height <= vp.height + 0.5, `tips at ${JSON.stringify(box)}`)
    await expect(tips.locator('[data-tips-way]')).toHaveCount(0)
    await shot(`tips-${label.replace(' ', '-')}-fluent`)
    await tips.evaluate(el => { el.scrollTop = el.scrollHeight })
    await shot(`tips-${label.replace(' ', '-')}-fluent-end`)
  })
}

test('the prompt tips say what Direct and Raw do with the rest', async t => {
  const { page, shot } = await open(t, { start: 'dorm room with a <young man>' })
  let tips = await openTips(page, 'Direct')
  await expect(tips.locator('[data-tips-way]')).toHaveText('Direct fills in lists and saved wildcards. Slots are sent as their words. Choose Fluent to vary them.')
  await expect(tips.locator('section h4').first()).toHaveText('Vary any part')
  await shot('tips-direct')
  await page.keyboard.press('Escape')
  await page.mouse.click(5, 5)
  await expect(tips).toHaveCount(0)
  tips = await openTips(page, 'Raw')
  await expect(tips.locator('[data-tips-way]')).toHaveText('Raw sends your prompt exactly as typed. Choose Fluent or Direct to use the rest.')
  await shot('tips-raw')
})

for (const width of [390, 900]) test(`numeric ages, custom ranges and presets at ${width}px`, async t => {
  const age = {
    list: 'person.age_band', label: 'Age', options: ['18-24', '25-29', '30-34', '35-39'],
    stages: [[18, 24], [25, 29], [30, 34], [35, 39]].map(([lo, hi]) => ({
      id: `${lo}-${hi}`, label: `${lo}–${hi}`, span: [lo, hi],
      years: Array.from({ length: hi - lo + 1 }, (_, i) => lo + i),
    })),
    legacy_stages: { 'young adult': Array.from({ length: 22 }, (_, i) => i + 18) },
  }
  const { page, mark, card, shot } = await open(t, { width, start: 'a <young man>', age })
  await mark(1).click()
  await card.locator('[data-filter="age"]').click()
  const readout = card.locator('[data-age-readout]')
  await expect(readout).toHaveText('Any age')
  await expect(card.locator('[data-age-preset]')).toHaveText(['18–24', '25–34'])
  const selected = () => page.evaluate(() => window.options().programChoices?.young_man?.seeds?.age)
  await card.getByLabel('Youngest age').fill('28')
  await card.getByLabel('Oldest age').fill('35')
  await expect.poll(selected).toEqual({ years: [28, 29, 30, 31, 32, 33, 34, 35] })
  await expect(readout).toHaveText('28–35')
  await shot(`age-ranges-${width}`)
  // Mid-drag the readout follows the handle; nothing is saved until release.
  await card.getByLabel('Youngest age').evaluate(el => { el.value = '30'; el.dispatchEvent(new Event('input', { bubbles: true })) })
  await expect(readout).toHaveText('30–35')
  await expect.poll(selected).toEqual({ years: [28, 29, 30, 31, 32, 33, 34, 35] })
  // A handle can't pass the other: the range closes to one year.
  await card.getByLabel('Youngest age').fill('38')
  await expect.poll(selected).toEqual({ years: [35] })
  await card.locator('[data-age-preset="25–34"]').click()
  await expect.poll(selected).toEqual({ years: Array.from({ length: 10 }, (_, i) => i + 25) })
  await expect(card.locator('[data-age-preset="25–34"]')).toHaveClass(/text-selection/)
  await card.locator('[data-age-any]').click()
  await expect.poll(selected).toBeUndefined()
  await expect(readout).toHaveText('Any age')
  const overflow = await card.evaluate(el => el.scrollWidth > el.clientWidth)
  assert.equal(overflow, false)
})

test('a person’s picks stay when the words of their slot are edited, and go once it isn’t a person', async t => {
  const descent = { label: 'Descent', parts: [{ id: 'East Asia', values: ['Korean', 'Japanese', 'Chinese'] }, { id: 'Europe', values: ['Irish', 'Swedish'] }] }
  const { page, mark, card, editor } = await open(t, { start: 'a <young man>', descent })
  const choices = () => page.evaluate(() => window.options().programChoices || {})
  await mark(1).click()
  await card.locator('[data-filter="descent"]').click()
  await card.locator('[data-region-box="East Asia"]').click()
  await expect.poll(choices).toEqual({ young_man: { seeds: { descent: { groups: { region: ['East Asia'] } } } } })
  // <young man> to <fit young man>: the same slot, its words edited. The descent stays (pinned
  // variants, written for the old words, would go: programChoices.test.ts).
  await editor.press('Home')
  for (let i = 0; i < 3; i++) await editor.press('ArrowRight')
  await page.keyboard.type('fit ')
  await editor.press('End')
  await expect.poll(() => text(page)).toBe('a <fit young man>')
  await expect.poll(choices, { timeout: 5000 }).toEqual({ fit_young_man: { seeds: { descent: { groups: { region: ['East Asia'] } } } } })
  // Its words edited to a thing that isn't a person: once read, the picks go.
  await editor.press('End')
  for (let i = 0; i < 4; i++) await editor.press('Backspace')
  await page.keyboard.type('lamp>')
  await expect.poll(() => text(page)).toBe('a <fit young lamp>')
  await expect.poll(choices, { timeout: 6000 }).toEqual({})
})

for (const theme of ['dark', 'light']) test(`descent: a region’s box picks it whole or clears it, its name opens it; some picked shows a dash, ${theme}`, async t => {
  const descent = { label: 'Descent', parts: [{ id: 'East Asia', values: ['Korean', 'Japanese', 'Chinese'] }, { id: 'Europe', values: ['Irish', 'Swedish'] }] }
  const { page, mark, card, shot } = await open(t, { theme, start: 'a <young man>', descent })
  await mark(1).click()
  await card.locator('[data-filter="descent"]').click()
  const seeds = () => page.evaluate(() => window.options().programChoices?.young_man?.seeds?.descent)
  const box = r => card.locator(`[data-region-box="${r}"]`)
  await expect(box('East Asia')).toHaveAttribute('aria-checked', 'false')
  // The box takes the region whole, and clears it.
  await box('East Asia').click()
  await expect.poll(seeds).toEqual({ groups: { region: ['East Asia'] } })
  await expect(box('East Asia')).toHaveAttribute('aria-checked', 'true')
  await box('East Asia').click()
  await expect.poll(seeds).toBeUndefined()
  // The name opens the region: no "All" row inside, just its heritages.
  await card.locator('[data-region="Europe"]').click()
  await expect(card.locator('[data-list] button')).toHaveText(['Irish', 'Swedish'])
  await card.locator('[data-heritage="Irish"]').click()
  await card.locator('[data-back]').click()
  await expect(box('Europe')).toHaveAttribute('aria-checked', 'mixed')
  await shot(`descent-mixed-${theme}`)
  // A dash fills to the whole region; picking the last heritage one by one does the same.
  await box('Europe').click()
  await expect.poll(seeds).toEqual({ groups: { region: ['Europe'] } })
  await box('Europe').click()
  await card.locator('[data-region="Europe"]').click()
  await card.locator('[data-heritage="Irish"]').click()
  await card.locator('[data-heritage="Swedish"]').click()
  await expect.poll(seeds).toEqual({ groups: { region: ['Europe'] } })
  await card.locator('[data-back]').click()
  await box('East Asia').click()
  await shot(`descent-regions-${theme}`)
  await card.locator('[data-descent-any]').click()
  await expect.poll(seeds).toBeUndefined()
  await card.locator('[data-region="East Asia"]').click()
  await card.locator('[data-heritage="Korean"]').click()
  await shot(`descent-inside-${theme}`)
})

for (const [pinned, shared] of [[true, false], [false, false], [true, true]]) {
  test(`Drop and Undo a custom option (pinned=${pinned}, generated=${shared}) preserves later edits`, async t => {
    const text = shared ? LIGHTS[0] : 'burnished sunrise'
    const run = { key: 'k0', version: 'slots-3', draws: [{ id: 'light', value: text, about: 'light', pool: 'pool_light' }] }
    const { page, calls, mark } = await open(t, { start: 'lit by <light>', run })
    await expect(mark(1)).toHaveAttribute('data-slot-look', 'varying')
    await page.evaluate(({ text, pinned }) => {
      window.options().programChoices = { light: { add: [text], ...(pinned ? { values: [text] } : {}) } }
    }, { text, pinned })
    const tile = page.locator('[data-results] .job-tile').first()
    await tile.hover()
    await tile.locator('[data-use-button]').click()
    await page.locator('[data-use-row="light"]').hover()
    await page.locator('[data-drop-part="light"]').click()
    const undo = page.locator('[data-undo-drop="light"]')
    await expect(undo).toBeVisible()
    assert.deepEqual(await page.evaluate(() => window.options().programChoices ?? {}), {})
    await page.evaluate(() => {
      window.options().variety = 0.99
      window.options().programChoices = { light: { add: ['later'], values: ['later'] } }
    })
    await undo.click()
    await expect.poll(() => page.evaluate(() => window.options().programChoices.light)).toEqual({
      add: ['later', text], values: pinned ? ['later', text] : ['later'],
    })
    const expected = shared ? [text] : []
    assert.deepEqual(calls.remove.map(r => r.text), expected)
    assert.deepEqual(calls.unremove.map(r => r.text), expected)
  })
}

test('Drop keeps Undo for the original pool when settings change during removal', async t => {
  const run = { key: 'k0', version: 'slots-3', draws: [{ id: 'light', value: LIGHTS[0], about: 'light', pool: 'pool_light' }] }
  const { page, calls, mark } = await open(t, { start: 'lit by <light>', run })
  await expect(mark(1)).toHaveAttribute('data-slot-look', 'varying')
  const tile = page.locator('[data-results] .job-tile').first()
  await tile.hover()
  await tile.locator('[data-use-button]').click()
  await page.route('**/prompt-programs/remove-variant', async route => {
    await page.evaluate(() => { window.options().variety = 0.99 })
    await route.fallback()
  })
  await page.locator('[data-use-row="light"]').hover()
  await page.locator('[data-drop-part="light"]').click()
  await page.locator('div.pointer-events-auto').filter({ hasText: 'dropped' }).getByRole('button', { name: 'Undo' }).click({ timeout: 5000 })
  await expect.poll(() => calls.unremove.length).toBe(1)
  assert.deepEqual(calls.unremove, calls.remove)
})
