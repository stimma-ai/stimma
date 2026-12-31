import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import vue from '@vitejs/plugin-vue'
import { chromium } from '@playwright/test'

const built = await build({ configFile: false, plugins: [vue()], logLevel: 'error',
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  build: { write: false, lib: { entry: fileURLToPath(new URL('./fixtures/selectionBrushCoverage.ts', import.meta.url)), formats: ['iife'], name: 'BrushTest' } },
})
const code = (Array.isArray(built) ? built : [built]).flatMap(result => result.output).find(item => item.type === 'chunk').code

async function openEditor(t, settings = {}, sourceScale = 3) {
  const browser = await chromium.launch({ headless: true })
  t.after(() => browser.close())
  const page = await browser.newPage({ deviceScaleFactor: 1, viewport: { width: 640, height: 440 } })
  await page.setContent(`<style>
    body { margin: 0; background: #555 } #app { position: relative; width: 600px; height: 400px }
    .absolute { position: absolute } .inset-0 { inset: 0 } .pointer-events-none { pointer-events: none }
  </style><div id="app"></div>`)
  await page.evaluate(scale => { window.sourceScale = scale }, sourceScale)
  await page.addScriptTag({ content: code })
  await page.evaluate(async settings => {
    Object.assign(window.brushTest.state, settings)
    await window.brushTest.nextTick()
    window.brushTest.washed = new Uint8Array(600 * 400)
  }, settings)
  return page
}

/** Drag a stroke, remembering every display pixel the overlay washed over. */
async function stroke(page, points) {
  // Ants from earlier strokes would count as wash; pointer-up redraws them.
  await page.evaluate(() => { window.brushTest.model.marchingAntsPaths.value = [] })
  await page.mouse.move(...points[0])
  await page.mouse.down()
  for (const point of points.slice(1)) await page.mouse.move(...point)
  await page.evaluate(() => {
    const { washed } = window.brushTest
    const pixels = document.querySelector('canvas').getContext('2d').getImageData(0, 0, 600, 400).data
    // Fully washed pixels sit at 30% opacity; skip the half-covered rim.
    for (let index = 0; index < washed.length; index++) {
      if (pixels[index * 4 + 3] >= 74) washed[index] = 1
    }
  })
  await page.mouse.up()
}

/** How many washed display pixels the finished selection leaves out. */
const missed = page => page.evaluate(() => {
  const { model, washed } = window.brushTest
  const canvas = model.getSelectionMask()
  const scale = canvas.width / 600
  const middle = Math.floor(scale / 2)
  const mask = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data
  let count = 0
  let weakest = 255
  // The outline as drawn, including the line itself.
  const ants = new Path2D()
  for (const path of model.marchingAntsPaths.value) {
    path.forEach((point, index) => index ? ants.lineTo(point.x, point.y) : ants.moveTo(point.x, point.y))
    ants.closePath()
  }
  const probe = document.createElement('canvas').getContext('2d')
  probe.lineWidth = Math.max(1, scale)
  let outsideAnts = 0
  for (let y = 0; y < 400; y++) for (let x = 0; x < 600; x++) {
    if (!washed[y * 600 + x]) continue
    const alpha = mask[((y * scale + middle) * canvas.width + x * scale + middle) * 4 + 3]
    weakest = Math.min(weakest, alpha)
    if (alpha <= 128) count++
    const at = [(x + 0.5) * scale, (y + 0.5) * scale]
    if (!probe.isPointInPath(ants, ...at, 'evenodd') && !probe.isPointInStroke(ants, ...at)) outsideAnts++
  }
  return { count, weakest, outsideAnts, outlines: model.marchingAntsPaths.value.length }
})

// Rows 54px apart under a 60px brush: the wash overlaps by 6px, no gaps.
const row = y => [[60, y], [300, y], [540, y]]

test('everything the brush overlay covered is inside the finished selection', async t => {
  const page = await openEditor(t)
  for (const y of [80, 134, 188, 242, 296]) await stroke(page, row(y))
  assert.deepEqual(await missed(page), { count: 0, weakest: 255, outsideAnts: 0, outlines: 1 })
})

test('the ants stay with the overlay around curves at actual size', async t => {
  const page = await openEditor(t, { brushSize: 40 }, 1)
  await stroke(page, Array.from({ length: 60 }, (_, index) =>
    [60 + index * 8, 200 + Math.sin(index / 5) * 110]))
  const { count, outsideAnts, outlines } = await missed(page)
  assert.deepEqual({ count, outsideAnts, outlines }, { count: 0, outsideAnts: 0, outlines: 1 })
})

test('passes that only just meet leave no seam', async t => {
  const page = await openEditor(t, { brushSize: 41 }, 1)
  await stroke(page, [[60, 180], [540, 180], [540, 221], [60, 221]])
  assert.deepEqual(await missed(page), { count: 0, weakest: 255, outsideAnts: 0, outlines: 1 })
})

test('one long scribble keeps a single outline that follows its edge', async t => {
  const page = await openEditor(t, { brushSize: 20 })
  // Down and back up in tight columns: far more edge than the image has.
  const columns = Array.from({ length: 14 }, (_, index) => 40 + index * 38)
  await stroke(page, columns.flatMap((x, index) => index % 2 ? [[x, 370], [x, 30]] : [[x, 30], [x, 370]]))
  assert.deepEqual(await missed(page), { count: 0, weakest: 255, outsideAnts: 0, outlines: 1 })
  // The ants close each path with a straight line, so it must already be closed.
  assert.ok(await page.evaluate(() => window.brushTest.model.marchingAntsPaths.value
    .every(path => path[0].x === path.at(-1).x && path[0].y === path.at(-1).y)))
})

test('feather softens outside the stroke and never thins what was covered', async t => {
  const page = await openEditor(t, { brushSize: 10, featherPx: 40 })
  await stroke(page, [[0, 200], [300, 200], [540, 200]])
  assert.deepEqual(await missed(page), { count: 0, weakest: 255, outsideAnts: 0, outlines: 1 })
  // Straight down from the 30px stroke's center, in source pixels.
  const { live, captured, frameEdge } = await page.evaluate(() => {
    const { model, captures } = window.brushTest
    const column = (canvas, x) => {
      const pixels = canvas.getContext('2d').getImageData(x, 600, 1, 80).data
      return Array.from({ length: 80 }, (_, index) => pixels[index * 4 + 3])
    }
    const mask = model.getSelectionMask()
    return { live: column(mask, 900), captured: column(captures[0], 900), frameEdge: column(mask, 0) }
  })
  assert.deepEqual(captured, live)
  for (const fade of [live, frameEdge]) {
    assert.equal(fade[10], 255)
    assert.ok(fade[35] > 64 && fade[35] < 192, `midway through the fade: ${fade[35]}`)
    assert.ok(fade[60] < 8, `past the fade: ${fade[60]}`)
    // A fade, not a step: no jump anywhere on the way out.
    fade.slice(1).forEach((alpha, index) =>
      assert.ok(fade[index] - alpha < 20, `${fade[index]} to ${alpha} at ${index}`))
  }
})

test('erasing removes everything the overlay covered', async t => {
  const page = await openEditor(t)
  await stroke(page, row(200))
  await page.evaluate(async () => {
    window.brushTest.state.combine = 'subtract'
    await window.brushTest.nextTick()
  })
  await stroke(page, [[300, 120], [300, 280]])
  const left = await page.evaluate(() => {
    const ctx = window.brushTest.model.getSelectionMask().getContext('2d')
    return [90, 300, 510].map(x => ctx.getImageData(x * 3 + 60, 600, 1, 1).data[3])
  })
  // The eraser is 60px wide, so 20px right of center is still under it.
  assert.deepEqual(left, [255, 0, 255])
})
