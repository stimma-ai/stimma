import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium } from '@playwright/test'
import config from '../vite.config.js'

// The agent's CSS and markup must style the sheet and nothing else, and must
// never make the browser fetch anything.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/contactSheetHtml.ts', import.meta.url)), name: 'ContactSheetHtmlTest', formats: ['iife'] } },
})
const script = (Array.isArray(built) ? built : [built]).flatMap(result => result.output).find(file => file.type === 'chunk').code

test('agent CSS stays inside the sheet and loads nothing', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const external = []
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.hostname === 'app.test') return route.fulfill({ contentType: 'text/html', body: '<html><body><main id="app">App</main></body></html>' })
    external.push(url.href)
    return route.fulfill({ status: 204 })
  })
  await page.goto('http://app.test/')
  await page.addScriptTag({ content: script })
  const result = await page.evaluate(() => {
    const { parseSheet } = window.SheetHtml
    const scope = '[data-sheet-scope="s1"]'
    const html = `<style>
      body:has(&) { display: none }
      :root { --cs-fg: red }
      .tile { color: rgb(1, 2, 3); background-image: u\\72l(https://evil.example/sheet-pixel) }
      .card, body:has(.tile) { outline: 3px solid red }
      .outer { .inner { color: red } }
      @font-face { font-family: x; src: url(https://evil.example/font) }
      @media (min-width: 1px) { .tile { padding: 2px } }
      [data-x="a\\""], body { border-top: 7px solid red }
      .pic { --pic: u\\72l(https://evil.example/custom); background-image: var(--pic) }
      .ok { --tone: rgb(4, 5, 6); border-left: 2px solid var(--tone) }
      @keyframes kept { to { opacity: 0.5 } }
      @media (max-width: 1px) { @keyframes conditional { to { opacity: 0 } } }
    </style>
    <div class="tile">tile</div>
    <div class="pic">pic</div>
    <div class="ok">ok</div>
    <div class="card" style="background: u\\72l(https://evil.example/inline); margin: 4px">card</div>
    <div class="inline-var" style="--pic: u\\72l(https://evil.example/inline-var); background-image: var(--pic)">x</div>`
    const parsed = parseSheet(html, scope)
    const host = document.createElement('div')
    host.setAttribute('data-sheet-scope', 's1')
    host.append(...Array.from(parsed.root.childNodes))
    const style = document.createElement('style')
    style.textContent = parsed.css
    document.body.append(style, host)
    const tile = host.querySelector('.tile')
    const card = host.querySelector('.card')
    return {
      css: parsed.css,
      bodyDisplay: getComputedStyle(document.body).display,
      bodyOutline: getComputedStyle(document.body).outlineStyle,
      bodyBorder: getComputedStyle(document.body).borderTopStyle,
      okBorder: getComputedStyle(host.querySelector('.ok')).borderLeftColor,
      tileColor: getComputedStyle(tile).color,
      tilePadding: getComputedStyle(tile).paddingTop,
      cardStyle: (card.getAttribute('style') || '') + (host.querySelector('.inline-var').getAttribute('style') || ''),
      cardMargin: getComputedStyle(card).marginTop,
    }
  })
  await page.waitForTimeout(300)
  assert.equal(result.bodyDisplay, 'block', 'nothing in a sheet hides the app')
  assert.equal(result.bodyOutline, 'none', 'a selector list cannot reach an ancestor')
  assert.equal(result.bodyBorder, 'none', 'an escaped quote cannot end the scope early')
  assert.equal(result.tileColor, 'rgb(1, 2, 3)', 'ordinary rules still style the sheet')
  assert.equal(result.okBorder, 'rgb(4, 5, 6)', 'plain custom properties still work')
  assert.equal(result.tilePadding, '2px', 'media queries are kept, scoped')
  assert.equal(result.cardMargin, '4px', 'safe inline styles are kept')
  assert.ok(!/url|evil/i.test(result.css + result.cardStyle), result.css + result.cardStyle)
  assert.ok(result.css.includes('kept'), 'top-level keyframes are kept')
  assert.ok(!result.css.includes('conditional'), 'keyframes never lose their condition')
  assert.deepEqual(external, [], 'no external requests')
})

test('the slideshow walks open sections, and a folded one only when opened from it', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html><body></body></html>' }))
  await page.goto('http://app.test/')
  await page.addScriptTag({ content: script })
  const lists = await page.evaluate(() => {
    const { parseSheet, sheetMediaList } = window.SheetHtml
    const { root } = parseSheet(`
      <stimma-section id="round-2" label="Round 2"><stimma-media id="v3" ref="media:3"></stimma-media></stimma-section>
      <stimma-section id="round-1" label="Round 1" collapsible collapsed><stimma-media id="v1" ref="media:1"></stimma-media></stimma-section>
      <stimma-section id="frames" label="Start frames" collapsible collapsed><stimma-media id="f1" ref="media:9"></stimma-media></stimma-section>`, '[s]')
    const ids = list => list.map(entry => entry.mediaId)
    return { open: ids(sheetMediaList(root, 'v3')), fromFolded: ids(sheetMediaList(root, 'v1')), all: ids(sheetMediaList(root, null, true)) }
  })
  assert.deepEqual(lists.open, [3])
  assert.deepEqual(lists.fromFolded, [3, 1])
  assert.deepEqual(lists.all, [3, 1, 9], 'everything still counts for "new since you looked"')
})

test('a tag left open does not swallow the sheet', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html><body></body></html>' }))
  await page.goto('http://app.test/')
  await page.addScriptTag({ content: script })
  const result = await page.evaluate(() => {
    const { root } = window.SheetHtml.parseSheet(`<stimma-review labels="Good, Bad">
      <stimma-section id="s1" label="One"><stimma-media-group>
        <stimma-media id="a" ref="media:1"/><stimma-media id="b" ref="media:2"/><stimma-media id="c" ref="media:3"></stimma-media>
      </stimma-media-group></stimma-section>`, '[data-x]')
    return {
      review: root.querySelector('stimma-review').childElementCount,
      section: root.querySelector('#s1').parentElement === root,
      tiles: [...root.querySelector('stimma-media-group').children].map(el => el.id),
    }
  })
  assert.deepEqual(result, { review: 0, section: true, tiles: ['a', 'b', 'c'] })
})
