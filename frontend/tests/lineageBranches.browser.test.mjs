import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Lineage in the info panel: each earlier step leads with the picture it made,
// and a step that took several things in forks into closed branches.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, cssCodeSplit: false, lib: { entry: fileURLToPath(new URL('./fixtures/lineageBranches.ts', import.meta.url)), name: 'LineageBranchesTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const css = output.find(item => item.type === 'asset' && item.fileName.endsWith('.css'))
const SHOTS = process.env.LINEAGE_SHOTS_DIR

async function open(t, name) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 420, height: 900 }, deviceScaleFactor: 2 })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html data-theme="dark"><body><div id="app"></div></body></html>' }))
  await page.goto('http://lineage-branches.test/')
  await page.addStyleTag({ content: String(css.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(n => window.show(n), name)
  const shot = async file => { if (SHOTS) await page.locator('[data-panel]').screenshot({ path: `${SHOTS}/${file}.png` }) }
  return { page, steps: page.getByTestId('provenance-step'), branches: page.getByTestId('provenance-branch'), shot }
}
const pictures = locator => locator.locator('[data-media]').evaluateAll(els => els.map(el => Number(el.dataset.media)))

test('a straight history: earlier steps lead with what they made, the item on screen is not repeated', async t => {
  const { page, steps, shot } = await open(t, 'line')
  await expect(steps).toHaveCount(3)
  assert.deepEqual(await pictures(page), [2, 1])
  await expect(page.getByText('Inputs', { exact: true })).toHaveCount(0)
  await steps.last().getByTestId('provenance-picture').click()
  assert.deepEqual(await page.evaluate(() => window.opened), [1])
  await shot('line')
})

test('start and end frame: each a closed branch that opens to its own step', async t => {
  const { page, steps, branches, shot } = await open(t, 'frames')
  await expect(steps).toHaveCount(1)
  assert.deepEqual(await pictures(page), [10, 20])
  await expect(branches.last()).toContainText('a harbor at night')
  await expect(page.getByText('Remix of')).toHaveCount(0)
  await branches.last().getByRole('button', { name: /^End frame a harbor/ }).click()
  await expect(steps).toHaveCount(2)
  await expect(branches.last().locator('[data-use="20"]')).toBeVisible()
  assert.deepEqual(await pictures(page.getByTestId('provenance-remix-of')), [7])
  await shot('frames-open')

  // Another item starts closed, though its branches have the same positions.
  await page.evaluate(() => window.show('clips'))
  await expect(steps).toHaveCount(1)
})

test('clips that fork again: the row shows the original frames, and branches open inside branches', async t => {
  const { page, steps, branches, shot } = await open(t, 'clips')
  assert.deepEqual(await pictures(branches.nth(0)), [30, 10, 20])
  assert.deepEqual(await pictures(branches.nth(1)), [40, 10])
  assert.deepEqual(await pictures(branches.nth(2)), [60])
  await shot('clips')
  await page.getByRole('button', { name: /^Clip 1 day/ }).click()
  await page.getByRole('button', { name: /^Start frame a harbor/ }).click()
  await expect(steps).toHaveCount(3)
  await shot('clips-open')

  // By keyboard, closing the clip closes what was inside it.
  const label = page.getByRole('button', { name: 'Clip 1', exact: true, expanded: true })
  await label.focus()
  await page.keyboard.press('Enter')
  await expect(steps).toHaveCount(1)
  // Focus stays on the branch, so the same key opens it again.
  await expect(page.getByRole('button', { name: /^Clip 1 day/ })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(label).toBeFocused()
})
