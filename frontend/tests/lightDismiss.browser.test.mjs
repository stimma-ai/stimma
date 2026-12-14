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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/lightDismiss.ts', import.meta.url)), name: 'LightDismissTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

async function fixture(t) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('http://light-dismiss.test/**', route => route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' }))
  await page.goto('http://light-dismiss.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return page
}

const tileClicks = page => page.evaluate(() => window.lightDismiss.tileClicks())

test('a click outside a menu only closes it, even on an element that stops its clicks', async t => {
  const page = await fixture(t)
  await page.getByRole('button', { name: 'First', exact: true }).click()
  await expect(page.getByRole('menu', { name: 'First' })).toBeVisible()
  await page.locator('[data-tile]').click()
  await expect(page.getByRole('menu', { name: 'First' })).toHaveCount(0)
  assert.equal(await tileClicks(page), 0, 'the dismissing click must not reach the tile')
  await page.locator('[data-tile]').click()
  assert.equal(await tileClicks(page), 1, 'the next click acts normally')
})

test('clicks inside the menu and its teleported layers keep it open', async t => {
  const page = await fixture(t)
  await page.getByRole('button', { name: 'First', exact: true }).click()
  await page.getByRole('button', { name: 'First item' }).click()
  await page.getByRole('button', { name: 'First picker' }).click()
  await expect(page.getByRole('menu', { name: 'First' })).toBeVisible()
  assert.deepEqual(await page.evaluate(() => window.lightDismiss.picked()), ['First', 'First picker'])
})

test('the trigger toggles, and another menu\'s trigger only closes the open one', async t => {
  const page = await fixture(t)
  const first = page.getByRole('button', { name: 'First', exact: true })
  await first.click()
  await first.click()
  await expect(page.getByRole('menu', { name: 'First' })).toHaveCount(0)
  await first.click()
  await page.getByRole('button', { name: 'Second', exact: true }).click()
  await expect(page.getByRole('menu', { name: 'First' })).toHaveCount(0)
  await expect(page.getByRole('menu', { name: 'Second' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Second', exact: true }).click()
  await expect(page.getByRole('menu', { name: 'Second' })).toBeVisible()
})

test('a right-click outside closes the menu without eating the next click', async t => {
  const page = await fixture(t)
  await page.getByRole('button', { name: 'First', exact: true }).click()
  await page.locator('[data-tile]').click({ button: 'right' })
  await expect(page.getByRole('menu', { name: 'First' })).toHaveCount(0)
  await page.locator('[data-tile]').click()
  assert.equal(await tileClicks(page), 1)
})

test('the shared action menu light-dismisses the same way', async t => {
  const page = await fixture(t)
  await page.evaluate(() => window.lightDismiss.openActionMenu())
  await expect(page.getByText('Rename')).toBeVisible()
  await page.locator('[data-tile]').click()
  assert.equal(await page.evaluate(() => window.lightDismiss.actionMenuOpen()), false)
  assert.equal(await tileClicks(page), 0)
})
