// The media menu's Tools list: likeliest tools first, every tool by job behind
// All tools, and the same tools found by typing in the menu's prompt.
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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/mobileMediaActions.ts', import.meta.url)), name: 'ToolListTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

const tool = (name, task_type) => ({ full_tool_id: `test:${name.toLowerCase().replaceAll(' ', '-')}`, tool_id: name, name, task_type, task_types: [task_type],
  provider_id: 'test', provider_name: 'Test provider', metadata: {}, availability: 'available', parameter_outline: { properties: { input_images: { type: 'array' } } } })
const TOOLS = [...Array.from({ length: 9 }, (_, i) => tool(`Editor ${i + 1}`, 'image-to-image')), tool('Enlarger', 'upscale-image'), tool('Cutter', 'remove-background')]

async function open(t, { phone, tools = TOOLS, format = 'png' }) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage(phone ? { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true } : { viewport: { width: 1200, height: 800 } })
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="app"></div></body></html>' })
    if (path.endsWith('/providers/tools')) return route.fulfill({ json: tools })
    if (path.endsWith('/tools/usage')) return route.fulfill({ json: [
      { tool_id: 'test:enlarger', task_type: 'upscale-image', source: 'image', weight: 5 },
      { tool_id: 'test:editor-7', task_type: 'image-to-image', source: 'image', weight: 3 },
      { tool_id: 'test:editor-2', task_type: 'image-to-image', source: 'video', weight: 90 },
    ] })
    if (/markers|projects|providers/.test(path)) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto(`http://tool-list.test/${phone ? '?viewport=compact&pointer=coarse' : ''}`)
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.evaluate(file_format => window.mobileMediaActions.openHeldMenu({
    id: 7, asset_id: 7, media_id: 42, file_format, file_hash: 'h', file_path: 'a.png', width: 1024, height: 1024, deleted_at: null,
    has_clip_embedding: true, has_face_embeddings: false, markers: [], tags: [],
  }), format)
  return page
}
const list = page => page.getByTestId('tool-list')
const rows = page => list(page).getByRole('button')

test('Tools opens on what you use for this media, and search knows the job', async t => {
  const page = await open(t, { phone: false })
  await page.getByRole('button', { name: 'Tools', exact: true }).hover()
  // Used first, then one tool for a job not covered yet.
  await expect(rows(page)).toHaveText([/^Enlarger\s*Upscale$/, /^Editor 7\s*Edit$/, /^Cutter\s*Remove background$/, /^All tools\s*11$/])
  await list(page).getByPlaceholder('Find a tool').fill('background')
  await expect(rows(page)).toHaveText([/^Cutter/])
  await page.keyboard.press('Enter')
  await expect.poll(() => page.evaluate(() => window.mobileMediaActions.route().params.fullToolId)).toBe('test:cutter')
})

test('All tools stays when a listed tool has another job', async t => {
  const page = await open(t, { phone: false, tools: [{ ...tool('Editor 7', 'image-to-image'), task_types: ['image-to-image', 'outpaint-image'] }] })
  await page.getByRole('button', { name: 'Tools', exact: true }).hover()
  await rows(page).filter({ hasText: 'All tools' }).click()
  await rows(page).filter({ hasText: 'Outpaint' }).click()
  await expect(rows(page).nth(1)).toHaveText(/^Editor 7/)
})

test('a clip\'s two upscaling jobs say which is which', async t => {
  const clip = { ...tool('Clip Enlarger', 'upscale-video'), parameter_outline: { properties: { input_videos: { type: 'array' } } } }
  const page = await open(t, { phone: false, tools: [...TOOLS, clip], format: 'mp4' })
  await page.getByRole('button', { name: 'Tools', exact: true }).hover()
  await rows(page).filter({ hasText: 'All tools' }).click()
  await expect(rows(page).filter({ hasText: 'Upscale' })).toHaveText([/^Upscale image/, /^Upscale video/])
})

test('typing in the menu\'s prompt finds tools; Enter still asks', async t => {
  const page = await open(t, { phone: false })
  await page.locator('[data-menu-ask-input]').fill('edit')
  const menu = page.locator('[data-context-menu]')
  await expect(menu.getByRole('button', { name: /^Editor \d/ })).toHaveCount(4)
  await expect(menu.getByText('Ask about this')).toBeVisible()
  await menu.getByRole('button', { name: /^Editor 7/ }).click()
  await expect.poll(() => page.evaluate(() => window.mobileMediaActions.route().params.fullToolId)).toBe('test:editor-7')
})

test('on a phone each level of Tools has one way back', async t => {
  const page = await open(t, { phone: true })
  await page.getByRole('button', { name: 'Tools', exact: true }).tap()
  await expect(page.getByRole('button', { name: 'Back to actions' })).toBeVisible()
  await rows(page).filter({ hasText: 'All tools' }).tap()
  await expect(page.getByRole('button', { name: 'Back to actions' })).toHaveCount(0)
  await rows(page).filter({ hasText: /^Edit/ }).tap()
  // The one in use leads its job.
  await expect(rows(page)).toHaveCount(10)
  await expect(rows(page).nth(1)).toHaveText(/^Editor 7/)
  await rows(page).first().tap()
  await expect(rows(page)).toHaveText([/^All tools$/, /^Edit\s*9$/, /^Upscale\s*1$/, /^Remove background\s*1$/])
  await rows(page).first().tap()
  await page.getByRole('button', { name: 'Back to actions' }).tap()
  await expect(page.locator('[data-context-menu]')).toBeVisible()
})
