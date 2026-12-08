import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Clicking a finished picture in a running task's strip opens the slideshow
// over the strip's finished pictures, so arrows walk the strip.

const base = config({})
const built = await build({
  ...base,
  configFile: false,
  logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: {
    write: false,
    minify: false,
    lib: {
      entry: fileURLToPath(new URL('./fixtures/chatQueue.ts', import.meta.url)),
      name: 'BackgroundTaskSlideshowTest',
      formats: ['iife'],
    },
  },
})
const bundle = (Array.isArray(built) ? built : [built]).flatMap(result => result.output).find(item => item.type === 'chunk').code

// 1x1 PNG.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64')

test('a finished picture in the task strip opens a slideshow over the strip', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const mediaFetched = []

  // Newest first, as the server sends them: one still generating, three done.
  const peekItems = [
    { item: 4, state: 'generating', prompt: 'four', generating_for_s: 3 },
    { item: 3, state: 'done', prompt: 'three', media_id: 703, file_format: 'png' },
    { item: 2, state: 'done', prompt: 'two', media_id: 702, file_format: 'png' },
    { item: 1, state: 'done', prompt: 'one', media_id: 701, file_format: 'png' },
  ]

  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="app"></div>' })
    if (path === '/api/chats/1') {
      return route.fulfill({ json: { id: 1, name: 'Strip test', model_slug: 'test', generation_settings: {} } })
    }
    if (path === '/api/chats/1/background') {
      return route.fulfill({
        json: {
          tasks: [{
            id: 'task-1',
            label: 'Generating images',
            state: 'running',
            counts: { done: 3, generating: 1, queued: 0, failed: 0, total: 4 },
          }],
          foreground: { counts: { generating: 0, queued: 0, preparing: 0, waiting: 0 } },
        },
      })
    }
    if (path === '/api/chats/1/background/task-1/items') {
      return route.fulfill({ json: { items: peekItems, total_items: peekItems.length } })
    }
    const media = path.match(/^\/api\/media\/(\d+)$/)
    if (media) {
      const id = Number(media[1])
      mediaFetched.push(id)
      return route.fulfill({
        json: { id, file_hash: `hash${id}`, file_format: 'png', media_type: 'image', width: 64, height: 64, filename: `${id}.png` },
      })
    }
    if (path.startsWith('/api/thumbnail/') || /^\/api\/media\/by-hash\/[^/]+\/file$/.test(path)) {
      return route.fulfill({ contentType: 'image/png', body: PNG })
    }
    if (/^\/api\/media\/\d+\/(faces|collections|projects|lineage)$/.test(path)) return route.fulfill({ json: [] })
    if (path.startsWith('/api/tools/providers')) return route.fulfill({ json: [] })
    if (path.endsWith('/items')) return route.fulfill({ json: { items: [], has_more: false } })
    if (path === '/api/models/available') {
      return route.fulfill({
        json: {
          models: [{ slug: 'test', name: 'Test', available: true, selectable: true, source: 'endpoint' }],
          global_default: 'test', cloud_status: 'available', llm_configured: true,
        },
      })
    }
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })

  await page.goto('http://strip.test/')
  await page.addScriptTag({ content: bundle })

  // Open the task's strip.
  await page.getByRole('button', { name: /Generating images/ }).click()
  const strip = page.getByTestId('background-task-peek')
  await expect(strip).toBeVisible()

  // The middle finished picture (702): strip order is 703, 702, 701.
  const tiles = strip.locator('> div')
  await expect(tiles).toHaveCount(4)
  await tiles.nth(2).locator('img, [data-media-id], button, div').first().click()

  const counter = page.getByText(/^\s*2 \/ 3\s*$/).first()
  try {
    await expect(counter).toBeVisible({ timeout: 5000 })
  } catch (error) {
    assert.fail(`${error.message}\nerrors: ${errors.join('; ')}\nmedia: ${mediaFetched.join(',')}`)
  }
  // Strip order: 703, 702, 701. The picture shown follows it.
  const shown = hash => expect(page.locator(`img[src*="/api/media/by-hash/${hash}/file"]:visible`)).toHaveCount(1)
  await shown('hash702')
  await page.keyboard.press('ArrowRight')
  await expect(page.getByText(/^\s*3 \/ 3\s*$/).first()).toBeVisible()
  await shown('hash701')
  await page.keyboard.press('ArrowLeft')
  await page.keyboard.press('ArrowLeft')
  await expect(page.getByText(/^\s*1 \/ 3\s*$/).first()).toBeVisible()
  await shown('hash703')
  // The slideshow is the strip's three pictures, nothing from the chat.
  assert.deepEqual([...new Set(mediaFetched)].sort(), [701, 702, 703])
  assert.deepEqual(errors, [])
})
