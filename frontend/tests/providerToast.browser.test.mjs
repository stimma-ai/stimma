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
  build: { write: false, lib: { entry: fileURLToPath(new URL('./fixtures/providerToast.ts', import.meta.url)), name: 'ProviderToastTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const PROVIDER = { provider_id: 'comfyui', provider_name: 'ComfyUI Workflows', provider_type: 'jsonrpc', status: 'connected', tool_count: 2, max_concurrent: 4, management_url: '/stp-v1/manage/' }
const DOWN = { provider_id: 'comfyui', provider_name: 'ComfyUI Workflows', level: 'warning', title: 'ComfyUI instance 127.0.0.1:8189 is down', body: "Stimma is running 1 job at a time instead of 4 until it's back.", action: 'manage', anchor: 'overview' }
const DOWN_TEXT = `${DOWN.title} — ${DOWN.body}`

async function openApp(t, { compact = false, managerAnswers = null } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: compact ? { width: 390, height: 800 } : { width: 1200, height: 800 }, hasTouch: compact })
  await page.clock.install()
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path === '/api/tools/providers') return route.fulfill({ json: [PROVIDER] })
    if (path.startsWith('/api/provider-manage/')) await managerAnswers
    if (path.startsWith('/api/provider-manage/')) return route.fulfill({ contentType: 'text/html', body: '<p>Manager</p>' })
    return route.fulfill({ json: path.endsWith('/tools') ? [] : {} })
  })
  await page.goto(`http://localhost/${compact ? '?viewport=compact' : ''}`)
  for (const file of output) {
    if (file.type === 'asset' && file.fileName.endsWith('.css')) await page.addStyleTag({ content: String(file.source) })
    if (file.type === 'chunk') await page.addScriptTag({ content: file.code })
  }
  await expect(page.getByRole('button', { name: 'ComfyUI Workflows' }).or(page.locator('.provider-manager button')).first()).toBeVisible()
  await page.clock.runFor(100)
  return page
}
const announce = page => page.evaluate(note => window.providerToastTest.serverEvent('provider_notification', note), DOWN)
const manager = page => page.locator('iframe[title="ComfyUI Workflows manager"]')

test('Open on a provider notice shows its manager', async t => {
  const page = await openApp(t)
  await announce(page)
  await page.getByRole('button', { name: 'Open', exact: true }).click()
  await expect(manager(page)).toBeVisible()
})

test('Open works on a phone while the header is hidden', async t => {
  const page = await openApp(t, { compact: true })
  await page.evaluate(() => window.providerToastTest.hideHeader())
  await announce(page)
  await page.getByRole('button', { name: 'Open', exact: true }).click()
  await expect(manager(page)).toBeVisible()
})

test('pressing the notice itself opens the manager; Dismiss only dismisses', async t => {
  const page = await openApp(t)
  await announce(page)
  await page.getByRole('button', { name: 'Dismiss' }).click()
  await expect(page.getByText(DOWN.title)).toHaveCount(0)
  await expect(manager(page)).toHaveCount(0)
  await announce(page)
  await page.getByText(DOWN.title).click()
  await expect(manager(page)).toBeVisible()
  await expect(page.getByText(DOWN.title)).toHaveCount(0)
})

test('Open on a second notice keeps the manager that is already showing', async t => {
  for (const compact of [false, true]) {
    const page = await openApp(t, { compact })
    for (let i = 0; i < 2; i++) {
      await announce(page)
      await page.getByRole('button', { name: 'Open', exact: true }).click()
      await expect(page.frameLocator('iframe').getByText('Manager')).toBeAttached()
      await page.clock.runFor(1000)
      await expect(page.getByRole('status', { name: 'Loading ComfyUI' })).toHaveCount(0)
      await expect(manager(page)).toHaveCSS('opacity', '1')
    }
  }
})

test('pressing a toast with an Undo does not undo', async t => {
  const page = await openApp(t)
  await page.evaluate(() => {
    window.undone = 0
    window.providerToastTest.addToast('Moved 1 asset to Trash', 'info', 8000, { label: 'Undo', onClick: () => { window.undone++ } })
  })
  await page.getByText('Moved 1 asset to Trash').click()
  assert.equal(await page.evaluate(() => window.undone), 0)
  await page.getByRole('button', { name: 'Undo' }).click()
  assert.equal(await page.evaluate(() => window.undone), 1)
})

test('a notice stays up while the pointer is on it', async t => {
  const page = await openApp(t)
  await announce(page)
  await page.getByText(DOWN.title).hover()
  await page.clock.runFor(30_000)
  await expect(page.getByText(DOWN.title)).toBeVisible()
  await page.mouse.move(5, 5)
  await page.clock.runFor(6_000)
  await expect(page.getByText(DOWN.title)).toHaveCount(0)
})

test('the manager shows it is loading while its provider is slow to answer', async t => {
  let answer
  const page = await openApp(t, { managerAnswers: new Promise(resolve => { answer = resolve }) })
  await announce(page)
  await page.getByRole('button', { name: 'Open', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Loading ComfyUI' })).toBeVisible()
  answer()
  await expect(page.frameLocator('iframe').getByText('Manager')).toBeAttached()
  await page.clock.runFor(1000)
  await expect(page.getByRole('status', { name: 'Loading ComfyUI' })).toHaveCount(0)
})

test('a long notice can be read in full', async t => {
  for (const compact of [false, true]) {
    const page = await openApp(t, { compact })
    await announce(page)
    const text = page.getByText(DOWN_TEXT)
    await expect(text).toBeVisible()
    const fits = await text.evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight)
    assert.ok(fits, `text is cut off (compact: ${compact})`)
    // The slide-in ends with the whole toast on screen.
    await expect.poll(async () => {
      const box = await page.locator('[data-toast-stack] > div').first().boundingBox()
      return box.x >= 16 && box.x + box.width <= page.viewportSize().width - 16
    }).toBe(true)
  }
})
