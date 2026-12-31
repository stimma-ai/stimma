// The toggles over a labeled grid: what they show, that they can be emptied,
// and that a grid is as you left it.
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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/gridToggles.ts', import.meta.url)), name: 'GridTogglesTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const labels = ['500', '1000', '2000'].flatMap(Steps => ['Chard', 'Dropstock'].map(LoRA => ({ Steps, LoRA })))
const cells = [0, 1].flatMap(row => labels.map((_, col) => ({
  row, col, resolved: { id: 100 + row * 10 + col, file_hash: `h${row}${col}`, file_format: 'png' },
})))
const grid = {
  title: 'Chard vs Dropstock', rows: 2, cols: 6, row_headers: ['Teapot', 'Fox'],
  col_headers: labels.map(l => `Steps ${l.Steps} · ${l.LoRA}`), cells,
}
// 2 is a later version of 1, and 4 one with only Chard left; 3 has no labels.
const chard = cells.filter(cell => cell.col % 2 === 0).map(cell => ({ ...cell, col: cell.col / 2 }))
const grids = {
  4: { ...grid, cols: 3, cells: chard, col_labels: labels.filter(l => l.LoRA === 'Chard'), view_id: 'v' },
  1: { ...grid, col_labels: labels, view_id: 'v' }, 2: { ...grid, col_labels: labels, view_id: 'v' }, 3: grid }

async function boot(t, id, context) {
  if (!context) {
    const browser = await chromium.launch()
    t.after(() => browser.close())
    context = await browser.newContext({ viewport: { width: 1280, height: 800 } })
  }
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    const content = path.match(/\/media\/(\d+)\/content$/)
    if (content) return route.fulfill({ json: grids[content[1]] })
    if (path.includes('thumbnail')) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>' })
    return route.fulfill({ json: path.endsWith('/markers') ? [] : {} })
  })
  await page.goto(`http://grid.test/?grid=${id}`)
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await expect(page.locator('tbody tr').or(page.getByTestId('grid-empty')).first()).toBeVisible()
  const chip = name => page.getByTestId('grid-toggles').getByRole('button', { name, exact: true })
  const cols = count => expect(page.locator('tbody tr').first().locator('td:has(.group)')).toHaveCount(count)
  return { page, context, chip, cols }
}

test('toggles narrow the grid down to nothing and back', { timeout: 30000 }, async t => {
  const { page, chip, cols } = await boot(t, 1)
  await cols(6)
  await expect(page.locator('thead tr')).toHaveCount(2)
  await chip('Dropstock').click()
  await cols(3)
  await expect(page.locator('thead tr')).toHaveCount(1)
  await chip('Chard').click()
  await expect(chip('Chard')).toHaveAttribute('aria-pressed', 'false')
  await expect(page.getByTestId('grid-empty')).toBeVisible()
  await chip('Chard').click()
  await cols(3)
  await chip('Chard').click()
  await page.getByTestId('grid-empty').getByRole('button', { name: 'Show all' }).click()
  await cols(6)
  await chip('1000').dblclick()
  await cols(2)
  await expect(chip('500')).toHaveAttribute('aria-pressed', 'false')
})

test('opening a cell steps through only what is showing', { timeout: 30000 }, async t => {
  const { page, chip, cols } = await boot(t, 1)
  await chip('Chard').click()
  await chip('500').click()
  await cols(2)
  await page.locator('tbody tr').nth(1).locator('td .group').nth(1).click()
  assert.deepEqual(await page.evaluate(() => window.gridTest.selected()), {
    row: 1, col: 1, id: 115, rows: 2, cols: 2, member: true, ids: [103, 105, 113, 115],
  })
})

test('a grid is as you left it, and so is its next version', { timeout: 30000 }, async t => {
  const { page, context, chip, cols } = await boot(t, 1)
  await chip('Dropstock').click()
  await chip('500').click()
  await cols(2)
  await page.evaluate(() => window.gridTest.open(false))
  await expect(page.locator('tbody')).toHaveCount(0)
  await page.evaluate(() => window.gridTest.open(true))
  await cols(2)
  const next = await boot(t, 2, context)
  await next.cols(2)
  await next.page.getByTestId('grid-toggles').getByRole('button', { name: 'Show all' }).click()
  await next.cols(6)
  assert.equal(await next.page.evaluate(() => Object.keys(localStorage).filter(key => key.includes('grid_toggles')).length), 0)
})

test('a version left with only what was switched off can still be shown', { timeout: 30000 }, async t => {
  const { context, chip, cols } = await boot(t, 1)
  await chip('Chard').click()
  await cols(3)
  const next = await boot(t, 4, context)
  await next.page.getByTestId('grid-empty').getByRole('button', { name: 'Show all' }).click()
  await next.cols(3)
})

test('a cell picked to compare is dropped when it is switched off', { timeout: 30000 }, async t => {
  const { page, chip, cols } = await boot(t, 1)
  await cols(6)
  await page.evaluate(() => window.gridTest.compare())
  await page.locator('tbody tr').first().locator('td .group').nth(0).click()
  await page.locator('tbody tr').first().locator('td .group').nth(1).click()
  assert.deepEqual(await page.evaluate(() => window.gridTest.picked()), [100, 101])
  await chip('Chard').click()
  await cols(3)
  assert.deepEqual(await page.evaluate(() => window.gridTest.picked()), [101])
})

test('a grid without labels has no toggles', { timeout: 30000 }, async t => {
  const { page, cols } = await boot(t, 3)
  await cols(6)
  await expect(page.getByTestId('grid-toggles')).toHaveCount(0)
  await expect(page.locator('thead')).toContainText('Steps 500 · Chard')
})
