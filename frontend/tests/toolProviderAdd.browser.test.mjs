import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Adding ComfyUI or an STP server: one action checks the connection and adds
// it; a failure stays on the form; nothing is added by leaving it.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/toolProviderAdd.ts', import.meta.url)), name: 'ToolProviderAddTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

async function boot(t, { wizard = false } = {}) {
  const tests = []
  let connects = true
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (url.pathname.endsWith('/tools/test-connection')) {
      tests.push(JSON.parse(route.request().postData()))
      return route.fulfill({ json: connects
        ? { success: true, tool_count: 3, provider_name: 'ComfyUI' }
        : { success: false, error: 'Connection refused', error_type: 'network' } })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto(`http://tool-add.test/${wizard ? '?wizard' : ''}`)
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return { page, tests, setConnects: value => { connects = value }, creates: () => page.evaluate(() => window.toolTest.creates.map(c => ({ ...c }))) }
}

test('ComfyUI: one Connect; a failure stays inline; success adds it once and opens its page', async t => {
  const { page, tests, setConnects, creates } = await boot(t)
  await page.getByText('ComfyUI', { exact: true }).click()
  await expect(page.getByRole('button', { name: 'Test connection' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Add provider' })).toHaveCount(0)

  setConnects(false)
  await page.getByTestId('tool-provider-connect').click()
  await expect(page.getByTestId('tool-provider-failure')).toContainText('isn’t running')
  assert.deepEqual(await creates(), [])

  // Editing the address clears the stale failure; leaving the field adds nothing.
  await page.getByTestId('comfy-address').fill('ws://render.local:8188/stp-v1')
  await expect(page.getByTestId('tool-provider-failure')).toHaveCount(0)
  await page.getByText('Start ComfyUI').click()
  assert.deepEqual(await creates(), [])

  setConnects(true)
  await page.getByTestId('tool-provider-connect').click()
  await expect(page.getByTestId('tool-provider-form')).toHaveCount(0)
  assert.deepEqual(await creates(), [{ id: 'comfyui', name: 'ComfyUI', type: 'websocket', url: 'ws://render.local:8188/stp-v1' }])
  assert.equal(tests.at(-1).url, 'ws://render.local:8188/stp-v1')
  // Settings shows the new provider's own page.
  await expect(page.getByText('Remove provider')).toBeVisible()
})

test('ComfyUI in the setup wizard returns to the list showing it connected', async t => {
  const { page, creates } = await boot(t, { wizard: true })
  await page.getByText('ComfyUI', { exact: true }).click()
  await page.getByTestId('tool-provider-connect').click()
  await expect(page.getByTestId('tool-provider-form')).toHaveCount(0)
  assert.equal((await creates()).length, 1)
  await expect(page.getByText('ComfyUI · ws://localhost:8188/stp-v1')).toBeVisible()
  await expect(page.getByText('Remove provider')).toHaveCount(0)
})

test('Cancel leaves the ComfyUI form without adding anything', async t => {
  const { page, creates } = await boot(t)
  await page.getByText('ComfyUI', { exact: true }).click()
  await page.getByTestId('comfy-address').fill('ws://other.local:8188/stp-v1')
  await page.getByRole('button', { name: 'Cancel' }).click()
  await expect(page.getByTestId('tool-provider-form')).toHaveCount(0)
  assert.deepEqual(await creates(), [])
})

test('Add STP provider checks before adding, with one primary action', async t => {
  const { page, tests, setConnects, creates } = await boot(t)
  await page.getByText('Add STP provider').click()
  await expect(page.getByRole('button', { name: 'Test connection' })).toHaveCount(0)
  await page.getByTestId('stp-name').fill('My tools')
  await page.getByTestId('stp-url').fill('ws://tools.local:9000/stp-v1')
  setConnects(false)
  await page.getByRole('button', { name: 'Add provider' }).click()
  await expect(page.getByTestId('tool-provider-failure')).toBeVisible()
  assert.deepEqual(await creates(), [])
  setConnects(true)
  await page.getByRole('button', { name: 'Add provider' }).click()
  await expect(page.getByTestId('tool-provider-form')).toHaveCount(0)
  assert.deepEqual(await creates(), [{ id: 'my-tools', name: 'My tools', type: 'websocket', url: 'ws://tools.local:9000/stp-v1' }])
  assert.equal(tests.length, 2)
})
