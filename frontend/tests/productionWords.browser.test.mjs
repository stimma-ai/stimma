// The words of a voice in the real video editor: each stands where it is said,
// a dragged title, sound or keyframe catches on them and says on which, a click
// on one takes the playhead there and leaves the selection alone, and a voice
// whose words are not known looks as it always did. The real program lays out
// every edit in a backend process; only the routes are fakes. With
// PRODUCTION_SHOTS_DIR set it keeps screenshots.
import assert from 'node:assert/strict'
import test from 'node:test'
import { spawn } from 'node:child_process'
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const backend = fileURLToPath(new URL('../../backend', import.meta.url))
const PROGRAM = `@production(width=640, height=360, fps=24, background="#101014")
def build(p):
    a = p.card("night", dur=5, color="#1B1430")
    b = p.card("day", dur=7, color="#2E4A3A")
    p.audio("line", "line", at=1.0, label="Each cup takes four days. One to throw")
    p.audio("other", "other", at=6.0, label="Then it goes in the kiln")
    p.text("days", "4 days", at=3.5, dur=1.5, enter="fade")
`
const python = `
import asyncio, json, sys
from productions.runner import run_program
from productions import bundle

def voice(id, media, said):
    return {'kind': 'audio', 'takes': [{'id': id, 'media_id': media, 'media_hash': f'h{media}', 'label': 'Voice', 'marks': {}, 'duration': 4.5, 'has_audio': True, 'said': said, 'sound': {'lufs': -18, 'from': 0.2, 'to': 4.0}}]}
SLOTS = {'line': voice('v1', 9, 'Each cup takes four days. One to throw'), 'other': voice('v2', 10, 'Then it goes in the kiln')}

async def main():
    for line in sys.stdin:
        tl = await run_program(program_source=${JSON.stringify(PROGRAM)}, slots=SLOTS, edits=bundle.merged_edits(None, json.loads(line)))
        print(json.dumps(tl), flush=True)

asyncio.run(main())
`
// [word, start, end, how sure of it, whether its time is], as the server answers.
const WORDS = [['Each', 0.22, 0.46], ['cup', 0.53, 0.84], ['takes', 1.02, 1.32], ['four', 1.35, 1.68], ['days.', 1.74, 2.16], ['One', 3.14, 3.36], ['to', 3.4, 3.48], ['throw', 3.5, 3.88]].map(w => [...w, 0.98, true])

const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
const server = spawn(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], { cwd: backend, stdio: ['pipe', 'pipe', 'inherit'] })
const answers = createInterface({ input: server.stdout })[Symbol.asyncIterator]()
let turn = Promise.resolve()
function timelineFor(edits) {
  const asked = turn.then(async () => {
    server.stdin.write(`${JSON.stringify(edits)}\n`)
    const { value, done } = await answers.next()
    if (done) throw new Error('the backend process ended')
    return JSON.parse(value)
  })
  turn = asked.catch(() => {})
  return asked
}
test.after(async () => {
  const gone = new Promise(resolve => server.once('exit', resolve))
  server.stdin.end()
  await gone
})
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionWordsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

async function boot(t, { width = 1180, height = 760, touch = false, speech, overrides = {}, unheard } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: width + 40, height: height + 40 }, colorScheme: 'dark', hasTouch: touch })
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  const calls = { timeline: [], speech: [] }
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path.endsWith('/preferences/experimental_productions')) return route.fulfill({ json: { value: { enabled: true } } })
    if (/\/productions\/media\/\d+\/timeline$/.test(path)) {
      const { edits } = request.postDataJSON()
      calls.timeline.push(edits)
      const timeline = await timelineFor({ ...edits, overrides: { ...overrides, ...edits.overrides } })
      if (unheard) timeline.unheard = unheard(calls)
      return page.isClosed() ? undefined : route.fulfill({ json: { ok: true, timeline } })
    }
    const said = path.match(/^\/api\/media\/(\d+)\/speech$/)
    if (said) {
      calls.speech.push(Number(said[1]))
      return route.fulfill({ json: speech ? speech(Number(said[1]), calls) : { state: 'words', words: Number(said[1]) === 9 ? WORDS : [['Then', 0.2, 0.34, 0.9, true]] } })
    }
    if (path.endsWith('/markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: path.endsWith('/draft') ? { edits: { overrides: {}, takes: {}, params: {} } } : {} })
  })
  await page.goto('http://production-words.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(({ width, height }) => new Promise(resolve => {
    const wait = () => (window.stage ? (window.stage.width.value = width, window.stage.height.value = height, resolve()) : setTimeout(wait, 20))
    wait()
  }), { width, height })
  await page.getByTestId('production-edit').click()
  await expect(page.locator('[data-item="line"]')).toBeVisible()
  return { page, calls }
}
const shot = async (page, name) => { if (SHOTS) { mkdirSync(SHOTS, { recursive: true }); await page.screenshot({ path: join(SHOTS, `${name}.png`) }) } }
const label = page => page.getByTestId('production-words-label')
/** Pixels a second, from where a five second shot begins and ends. */
const scale = async page => (await page.locator('[data-item="night"]').boundingBox()).width / 5
const words = (page, id = 'line') => page.locator(`[data-item="${id}"] [data-word]`).allTextContents()
async function zoomIn(page, times, from = 0) {
  for (let i = 0; i < times; i++) await page.getByRole('button', { name: 'Zoom in' }).click()
  const pps = await scale(page)
  await page.getByTestId('production-strip').evaluate((el, left) => { el.scrollLeft = left }, from * pps)
}
/** Hold an item and take it `dx` pixels along; `drop` lets go. */
async function hold(page, selector) {
  // Once it stands still: opening the dope sheet moves everything.
  await page.locator(selector).first().hover({ trial: true })
  const b = await page.locator(selector).first().boundingBox()
  const from = { x: b.x + Math.min(b.width / 2, 30), y: b.y + b.height / 2 }
  await page.mouse.move(from.x, from.y)
  await page.mouse.down()
  return { to: dx => page.mouse.move(from.x + dx, from.y, { steps: 3 }), drop: () => page.mouse.up() }
}
const lastStart = calls => calls.timeline.at(-1)?.overrides?.days?.in_delta

test('words stand where they are said, and a title dragged with the whole video in view says which it is on', async (t) => {
  const { page, calls } = await boot(t)
  await expect.poll(() => words(page)).not.toEqual([])
  const pps = await scale(page)
  const line = await page.locator('[data-item="line"]').boundingBox()
  const each = await page.locator('[data-word="line:0"]').boundingBox()
  assert.ok(Math.abs(each.x - line.x - 0.22 * pps) < 5, 'the first word is at its time')
  // Its words are its name.
  await expect(page.locator('[data-item="line"]')).not.toContainText('Each cup takes four days. One to throw')

  // "four" is said at 2.35 s; the title is at 3.5 s.
  const title = await hold(page, '[data-item="days"]')
  await title.to((2.35 - 3.5) * pps)
  await expect(label(page)).toHaveText('on “four”')
  await expect(page.locator('[data-word="line:3"]')).toHaveClass(/bg-selection/)
  await shot(page, 'words-on')
  await title.to((2.35 - 0.125 - 3.5) * pps - 1)
  await expect(label(page)).toHaveText('just before “four”')
  // Alt lets go of it.
  await page.keyboard.down('Alt')
  await title.to((2.35 - 0.125 - 3.5) * pps - 2)
  await expect(label(page)).not.toContainText('just before')
  await page.keyboard.up('Alt')
  await title.to((2.35 - 3.5) * pps)
  await title.drop()
  // The frame the word starts in (56), from frame 84.
  await expect.poll(() => lastStart(calls)).toBeCloseTo((56 - 84) / 24, 4)
  await expect(label(page)).toHaveCount(0)
})

test('a title moved whole goes on the playhead with either end, over any word', async (t) => {
  const { page } = await boot(t)
  await expect.poll(() => words(page)).not.toEqual([])
  const pps = await scale(page)
  // The playhead where the title ends when it starts a little after "takes" (2.02 s).
  const ruler = await page.getByTestId('production-ruler').boundingBox()
  const night = await page.locator('[data-item="night"]').boundingBox()
  await page.mouse.click(night.x + 3.54 * pps, ruler.y + 8)
  const title = await hold(page, '[data-item="days"]')
  await title.to((3.54 - 5) * pps)
  await expect(label(page)).toHaveText('at the playhead')
  await title.drop()
})

test('zoomed out the words come up large over the edge, zoomed in they are read on the strip', async (t) => {
  const { page } = await boot(t, { width: 760 })
  await expect.poll(() => words(page)).not.toEqual([])
  assert.ok(await scale(page) < 80)
  let title = await hold(page, '[data-item="days"]')
  await title.to((2.35 - 3.5) * await scale(page))
  const close = page.getByTestId('production-words-closeup')
  await expect(close).toContainText('four')
  await expect(close).toContainText('days.')
  await expect(close.getByTestId('production-words-label')).toHaveText('on “four”')
  await shot(page, 'words-close-up')
  await page.keyboard.press('Escape')
  await title.to(0)
  await title.drop()
  await expect(close).toHaveCount(0)

  await zoomIn(page, 3, 2)
  await expect.poll(() => words(page)).toEqual(WORDS.map(w => w[0]))
  title = await hold(page, '[data-item="days"]')
  await title.to((3.16 + 0.125 - 3.5) * await scale(page))
  await expect(label(page)).toHaveText('just after “days”')
  await expect(close).toHaveCount(0)
  await shot(page, 'words-zoomed-in')
  await title.drop()
})

test('a cut and a keyframe catch on words too', async (t) => {
  const { page } = await boot(t)
  await expect.poll(() => words(page)).not.toEqual([])
  const pps = await scale(page)
  const cut = await hold(page, '[data-join="day"]')
  await cut.to((4.14 - 5) * pps - 4)
  await cut.to((4.14 - 5) * pps)
  await expect(label(page)).toHaveText('on “One”')
  await cut.drop()
  await page.keyboard.press('Home')
  await page.locator('[data-item="days"]').click()
  await page.getByTestId('production-keyframes').click()
  const key = await hold(page, '[data-key="days|opacity|1"]')
  // The fade's second key is at 3.5 s and a bit; "One" is at 4.14 s.
  const at = Number((await page.locator('[data-key="days|opacity|1"]').getAttribute('title')).match(/0:0(\d\.\d+)/)[1])
  await key.to((4.14 - at) * pps)
  await expect(label(page)).toHaveText('on “One”')
  await key.drop()
})

test('a click on a word takes the playhead there and leaves the selection alone', async (t) => {
  const { page } = await boot(t)
  await expect.poll(() => words(page)).not.toEqual([])
  await zoomIn(page, 1)
  await page.locator('[data-item="days"]').click()
  const at = async () => Number(await page.getByTestId('production-ruler').getAttribute('aria-valuenow'))
  await page.locator('[data-word="line:3"]').click()
  await expect.poll(at).toBeCloseTo(2.3, 1)
  await expect(page.locator('[data-item="days"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator('[data-item="line"]')).toHaveAttribute('aria-pressed', 'false')
  // Also when the playhead is on it already.
  await page.locator('[data-word="line:3"]').click()
  await expect(page.locator('[data-item="line"]')).toHaveAttribute('aria-pressed', 'false')
  // From word to word.
  await page.keyboard.press('Control+ArrowRight')
  await expect.poll(at).toBeCloseTo(2.7, 1)
  await page.keyboard.press('Alt+ArrowLeft')
  await page.keyboard.press('Alt+ArrowLeft')
  await expect.poll(at).toBeCloseTo(2.0, 1)
  await expect(page.locator('[data-item="days"]')).toHaveAttribute('aria-pressed', 'true')
  // The rest of the block is the voice's own.
  const b = await page.locator('[data-item="line"]').boundingBox()
  await page.mouse.click(b.x + b.width - 6, b.y + b.height - 4)
  await expect(page.locator('[data-item="line"]')).toHaveAttribute('aria-pressed', 'true')
})

test('a voice looks as before until its words are there; unsure ones are not caught on', async (t) => {
  const { page } = await boot(t, {
    speech: (id, calls) => (id === 10 ? { state: 'unclear', words: [] }
      : calls.speech.filter(x => x === 9).length < 2 ? { state: 'pending', words: [] } : { state: 'words', words: WORDS.map(w => (w[0] === 'four' ? [...w.slice(0, 4), false] : w)) }),
  })
  await expect(page.locator('[data-item="line"]')).toContainText('Each cup takes four days. One to throw')
  await expect(page.locator('[data-item="other"]')).toContainText('Then it goes in the kiln')
  await expect.poll(() => words(page)).not.toEqual([])
  assert.deepEqual(await words(page, 'other'), [])
  const pps = await scale(page)
  const title = await hold(page, '[data-item="days"]')
  await title.to((2.4 - 3.5) * pps)
  await expect(label(page)).toHaveText('near “four”')
  await title.drop()
})

test('two voices at once have a row each, with room for their words, and a word is clicked with the tracks scrolled', async (t) => {
  const { page } = await boot(t, { height: 430, overrides: { other: { shift: -3 } } })
  await expect.poll(() => words(page, 'other')).toEqual(['Then'])
  await expect.poll(() => words(page)).not.toEqual([])
  const [line, other] = await Promise.all(['line', 'other'].map(id => page.locator(`[data-item="${id}"]`).boundingBox()))
  assert.ok(Math.abs(line.y - other.y) >= 28, JSON.stringify({ line, other }))
  const strip = page.getByTestId('production-strip')
  await strip.evaluate(el => { el.scrollTop = el.scrollHeight })
  assert.ok(await strip.evaluate(el => el.scrollTop) > 0, 'the tracks scroll')
  await page.locator('[data-word="other:0"]').click()
  await expect.poll(async () => Number(await page.getByTestId('production-ruler').getAttribute('aria-valuenow'))).toBeCloseTo(3.2, 1)
  await expect(page.locator('[data-item="other"]')).toHaveAttribute('aria-pressed', 'false')
  await shot(page, 'words-two-rows')
})

test('a video laid out before the words were there, a failed try too, is laid out again when they are, once', async (t) => {
  const heard = calls => calls.speech.filter(x => x === 10).length > 1
  // Whatever the server says then, it is not asked over and over.
  const { page, calls } = await boot(t, { unheard: () => [10],
    speech: (id, calls) => (id === 10 && !heard(calls) ? { state: 'failed', words: [] } : { state: 'words', words: id === 9 ? WORDS : [['Then', 0.2, 0.34, 0.9, true]] }) })
  await expect.poll(() => words(page)).not.toEqual([])
  const before = calls.timeline.length
  await expect.poll(() => calls.timeline.length, { timeout: 8000 }).toBe(before + 1)
  assert.ok(heard(calls))
  await expect.poll(() => words(page, 'other')).toEqual(['Then'])
  await page.waitForTimeout(700)
  assert.equal(calls.timeline.length, before + 1)
})

test('a tap on a line takes the playhead to the nearest word', async (t) => {
  const { page } = await boot(t, { width: 390, height: 720, touch: true })
  await expect.poll(() => words(page)).not.toEqual([])
  const b = await page.locator('[data-word="line:0"]').boundingBox()
  await page.touchscreen.tap(b.x + b.width / 2, b.y + b.height + 8)
  await expect.poll(async () => Number(await page.getByTestId('production-ruler').getAttribute('aria-valuenow'))).toBeCloseTo(1.2, 1)
  await expect(page.locator('[data-item="line"]')).toHaveAttribute('aria-pressed', 'false')
  await shot(page, 'words-phone')
  // Tapped again, the line itself.
  await page.touchscreen.tap(b.x + b.width / 2, b.y + b.height + 8)
  await expect(page.locator('[data-item="line"]')).toHaveAttribute('aria-pressed', 'true')
})
