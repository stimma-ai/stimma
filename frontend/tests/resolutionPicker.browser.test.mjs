import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/resolutionPicker.ts', import.meta.url)), name: 'ResolutionTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

test('local 4 MP, custom dimensions, and cloud aspect limits in the rendered picker', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.setContent('<div id="app"></div>')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.locator('#app button').click()
  const slider = page.getByRole('slider', { name: 'Output size' })
  await expect(slider).toHaveAttribute('max', '2')
  await page.getByRole('button', { name: '21:9', exact: true }).click()
  await expect(slider).toHaveAttribute('max', '2')
  const dimensions = page.getByRole('spinbutton')
  assert.deepEqual(await dimensions.evaluateAll(els => els.map(el => Number(el.value))), [3136, 1344])

  await dimensions.nth(0).fill('4096')
  await dimensions.nth(0).press('Tab')
  await expect(dimensions.nth(0)).toHaveValue('4096')
  await expect(dimensions.nth(1)).toHaveValue('1344')
  await expect(page.getByText(/Custom size ·/)).toBeVisible()
  await expect(slider).toHaveAttribute('max', '2')
  await page.keyboard.press('Escape')
  await page.locator('#app button').click()
  await expect(dimensions.nth(0)).toHaveValue('4096')
  await slider.focus()
  await slider.press('Home')
  await expect(page.getByText(/Custom size ·/)).toHaveCount(0)

  await page.evaluate(() => {
    const s = window.resolutionTest
    s.schema = { width: { minimum: 128, maximum: 2048, 'x-step': 16 }, height: { minimum: 128, maximum: 2048, 'x-step': 16 } }
    s.policy = { ...s.policy, ratio: '21:9', mp: 4 }
  })
  await expect(dimensions.nth(0)).toHaveValue('2048')
  await expect(dimensions.nth(1)).toHaveValue('880')
  assert.ok(Math.abs(Number(await slider.getAttribute('max')) - Math.log2(12 / 7)) < 0.001)
  await expect(page.getByText(/Size reduced to/)).toBeVisible()
  await page.getByRole('button', { name: '1:1', exact: true }).click()
  await expect(slider).toHaveAttribute('max', '2')
  await expect(dimensions.nth(1)).toHaveValue('2048')
})

test('size legend labels sit under the slider thumb', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 520, height: 700 } })
  await page.setContent('<div id="app"></div>')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  // Theme tokens aren't loaded here; paint the thumb so its position can be read from pixels.
  await page.addStyleTag({ content: 'input[type=range]::-webkit-slider-thumb { background: rgb(255, 0, 0) !important }' })
  await page.locator('#app button').click()
  const slider = page.getByRole('slider', { name: 'Output size' })
  const legend = page.locator('div.relative.h-4').filter({ has: page.locator('span') })
  const labels = await legend.locator('span').evaluateAll(els => els.map(el => el.textContent.trim()))
  const inner = labels.slice(0, -2)
  assert.ok(inner.length >= 2, `expected interior ticks, got ${labels}`)
  for (const label of inner) {
    // Place the thumb directly (no input event), so dimension rounding can't move it off the tick value.
    await slider.evaluate((el, v) => { el.value = String(v) }, Math.log2(Number(label)))
    const box = await slider.boundingBox()
    const png = (await page.screenshot({ clip: { x: box.x, y: box.y - 6, width: box.width, height: box.height + 12 } })).toString('base64')
    // The thumb is the only saturated pixel run on the track row; find its center column.
    const thumbX = box.x + await page.evaluate(async src => {
      const img = new Image(); img.src = `data:image/png;base64,${src}`; await img.decode()
      const c = document.createElement('canvas'); c.width = img.width; c.height = img.height
      const g = c.getContext('2d'); g.drawImage(img, 0, 0)
      const row = g.getImageData(0, Math.floor(img.height / 2), img.width, 1).data
      const hits = []
      for (let x = 0; x < img.width; x++) { const [r, gg, b] = row.slice(x * 4, x * 4 + 3); if (Math.max(r, gg, b) - Math.min(r, gg, b) > 60) hits.push(x) }
      return (hits[0] + hits.at(-1) + 1) / 2
    }, png)
    const lb = await legend.locator('span', { hasText: new RegExp(`^${label.replace('.', '\\.')}$`) }).boundingBox()
    const labelX = lb.x + lb.width / 2
    assert.ok(Math.abs(labelX - thumbX) <= 1.5, `${label} MP label at ${labelX.toFixed(1)} but thumb at ${thumbX.toFixed(1)}`)
  }
})

test('fixed-size edits show the finished dimensions and disclose a smaller result before Run', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.setContent('<div id="app"></div>')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(() => {
    const s = window.resolutionTest
    s.schema = { width: { 'x-allowed-dimensions': [[1248, 832], [1344, 756], [2720, 1530]] }, height: {} }
    s.image = { width: 1920, height: 1200 }
    s.policy = { ...s.policy, followShape: true, followSize: true }
  })
  const trigger = page.locator('#app button')
  await expect(trigger).toContainText('1248 × 780')
  await expect(trigger).toContainText('Smaller')
  await trigger.click()
  await expect(page.getByText(/smaller than the 1920 × 1200 reference/)).toBeVisible()
  await page.evaluate(() => { window.resolutionTest.image = { width: 2560, height: 1440 } })
  await expect(trigger).toContainText('1344 × 756')
  await expect(page.getByText(/smaller than the 2560 × 1440 reference/)).toBeVisible()
  await page.evaluate(() => { window.resolutionTest.image = { width: 2720, height: 1530 } })
  await expect(trigger).toContainText('2720 × 1530')
  await expect(page.getByText(/same size as the reference/)).toBeVisible()
})
