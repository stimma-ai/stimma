import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Expose state only in the in-memory fixture build. Replay, stage publication,
// sidebar events and lifecycle hooks all remain the production implementation.
const observe = {
  name: 'editor-rendering-observer', enforce: 'pre',
  transform(source, id) {
    if (!id.endsWith('/src/views/ImageEditorView.vue')) return
    return source.replace('</script>', 'defineExpose({ stack, composite, cropInput, rendering, loading, error, render, editorRenderer })\n</script>')
  },
}
const base = config({})
const built = await build({
  ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  plugins: [observe, ...base.plugins],
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: {
    entry: fileURLToPath(new URL('./fixtures/editorRendering.ts', import.meta.url)), name: 'EditorRenderingTest', formats: ['iife'],
  } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

async function fixture(t, { blockBase = false, journal = [], print = false } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } })
  const errors = []
  const headUploads = []
  page.on('pageerror', error => errors.push(error.message))
  let releaseBase, baseStarted
  const held = new Promise(resolve => { releaseBase = resolve })
  const started = new Promise(resolve => { baseStarted = resolve })
  // This document starts committed, so teardown doesn't exercise save behavior.
  const doc = { format: 'stimma-image-stack', version: 1,
    base: { asset_id: 1, revision_id: 1, media_id: 1, file_hash: 'base', width: 240, height: 120 },
    canvas: { width: 240, height: 120 }, edits: [{ id: 'crop', class: 'parametric', enabled: true,
      label: 'Crop', exec: { kind: 'crop' }, params: { rect: { x: 0.25, y: 0.5, width: 0.5, height: 1 } } }],
  }
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app" style="height:850px"></div>' })
    if (path === '/api/image-stack/open') return route.fulfill({ json: { document_id: 'fixture', document: doc, base: doc.base, head_revision_id: 1 } })
    if (print && /^\/api\/media\/[12]$/.test(path)) {
      const id = Number(path.at(-1))
      return route.fulfill({ json: { id, sidecars: [{
        format: 'scalable_image.source', status: 'available',
        props_schema: { title: { type: 'str', display_name: 'Title', default: 'Hello' } },
        props: { title: id === 1 ? 'Hello' : 'Goodbye' },
      }] } })
    }
    if (path.endsWith('/file')) {
      baseStarted()
      if (blockBase) await held
      return route.fulfill({ contentType: 'image/png', body: Buffer.from(await page.evaluate(() => {
        const canvas = document.createElement('canvas')
        canvas.width = 240; canvas.height = 120
        const ctx = canvas.getContext('2d')
        ctx.fillStyle = 'red'; ctx.fillRect(0, 0, 120, 120)
        ctx.fillStyle = 'blue'; ctx.fillRect(120, 0, 120, 120)
        return canvas.toDataURL('image/png').split(',')[1]
      }), 'base64') })
    }
    // A fresh fixture has no persisted materialized head: exercise real replay.
    if (path.endsWith('/payloads') && route.request().method() === 'POST') {
      const request = route.request()
      const form = await new Response(request.postDataBuffer(), { headers: request.headers() }).formData()
      headUploads.push({ name: form.get('name'), subdir: form.get('subdir') })
      return route.fulfill({ json: { ref: `cache/${form.get('name')}` } })
    }
    if (path.includes('/payloads/')) return route.fulfill({ status: 404 })
    if (path.endsWith('/journal')) return route.fulfill({ json: { entries: journal } })
    if (path.includes('tools') || path.includes('markers') || path.includes('fonts')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://editor.test/')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await started
  return { page, errors, releaseBase, headUploads }
}

async function pixels(page) {
  return page.evaluate(() => {
    const { composite, cropInput } = window.editorTest
    const describe = canvas => canvas ? { size: [canvas.width, canvas.height],
      pixel: [...canvas.getContext('2d').getImageData(10, 10, 1, 1).data] } : null
    return { composite: describe(composite), cropInput: describe(cropInput) }
  })
}

test('the real editor replays sidebar visibility changes and keeps Crop input uncropped', async t => {
  const { page, errors } = await fixture(t)
  await expect.poll(() => page.evaluate(() => window.editorTest.loading)).toBe(false)
  assert.deepEqual((await pixels(page)).composite, { size: [120, 120], pixel: [255, 0, 0, 255] })
  await page.locator('[data-op-id="crop"]').dblclick()
  await expect.poll(() => page.evaluate(() => window.editorTest.cropInput?.width)).toBe(240)
  assert.deepEqual(await pixels(page), {
    composite: { size: [120, 120], pixel: [255, 0, 0, 255] },
    cropInput: { size: [240, 120], pixel: [255, 0, 0, 255] },
  })
  await page.getByRole('button', { name: 'Hide this edit', exact: true }).click()
  await expect.poll(() => page.evaluate(() => window.editorTest.composite?.width)).toBe(240)
  assert.equal(await page.evaluate(() => window.editorLiveFrame('1').canvas.width), 240)
  await page.getByRole('button', { name: 'Show this edit', exact: true }).click()
  await expect.poll(() => page.evaluate(() => window.editorTest.composite?.width)).toBe(120)
  assert.equal(await page.evaluate(() => window.editorTest.error), null)
  assert.deepEqual(errors, [])
})

test('closing the real editor while its base is decoding cannot resurrect its live preview', async t => {
  const { page, errors, releaseBase } = await fixture(t, { blockBase: true })
  await expect.poll(() => page.evaluate(() => window.editorTest.rendering)).toBe(true)
  await page.evaluate(() => window.unmountEditor())
  releaseBase()
  await expect.poll(() => page.evaluate(() => window.editorTest.rendering)).toBe(false)
  assert.equal(await page.evaluate(() => !!window.editorLiveFrame('1')), false)
  assert.equal(await page.evaluate(() => window.editorTest.composite), null)
  assert.deepEqual(errors, [])
})

test('a finished crop drag is one undo step, with nothing empty after it', async t => {
  const { page, errors } = await fixture(t)
  await expect.poll(() => page.evaluate(() => window.editorTest.loading)).toBe(false)
  await page.locator('[data-op-id="crop"]').dblclick()
  await expect.poll(() => page.evaluate(() => window.editorTest.cropInput?.width)).toBe(240)
  const box = await page.locator('canvas.touch-none').boundingBox()
  const center = { x: box.x + box.width / 2, y: box.y + box.height / 2 }
  await page.mouse.move(center.x, center.y)
  await page.mouse.down()
  await page.mouse.move(center.x + 15, center.y, { steps: 3 })
  await page.mouse.up()
  await expect.poll(() => page.evaluate(() => window.editorTest.stack.journal.value.length)).toBeGreaterThan(0)
  await page.waitForTimeout(200)
  const journal = await page.evaluate(() => window.editorTest.stack.journal.value.map(entry => entry.forward.params))
  assert.equal(journal.length, 1, JSON.stringify(journal))
  assert.ok(journal[0].rect)
  assert.deepEqual(errors, [])
})

test('a reopened stack regenerates missing head pixels and can undo its persisted crop', async t => {
  const journal = [{ seq: 1, action: 'add_op', inverse: { op_id: 'crop' } }]
  const { page, errors, headUploads } = await fixture(t, { journal })
  await expect.poll(() => page.evaluate(() => window.editorTest.stack.canUndo.value)).toBe(true)
  await expect.poll(() => pixels(page).then(p => p.composite)).toEqual({
    size: [120, 120], pixel: [255, 0, 0, 255],
  })
  await expect.poll(() => headUploads.length).toBe(1)
  assert.match(headUploads[0].name, /^head-[0-9a-f]{8}\.png$/)
  assert.equal(headUploads[0].subdir, 'cache')
  await page.evaluate(() => { window.editorTest.stack.undo(); return window.editorTest.render() })
  assert.deepEqual((await pixels(page)).composite, { size: [240, 120], pixel: [255, 0, 0, 255] })
  assert.deepEqual(errors, [])
})

for (const leave of [false, true]) {
  test(`failed Print render on ${leave ? 'exit' : 'Save'} stays dirty until Save retries the new base`, async t => {
    const { page, errors } = await fixture(t, { print: true })
    const saves = []
    let fail = true
    await page.route('**/print-base', route => {
      assert.equal(route.request().postDataJSON().props.title, 'Goodbye')
      return fail ? route.fulfill({ status: 422, json: { detail: 'Render failed.' } })
        : route.fulfill({ json: { media_id: 2, file_hash: 'updated' } })
    })
    await page.route('**/save-edit', async route => {
      const request = route.request()
      const form = await new Response(request.postDataBuffer(), { headers: request.headers() }).formData()
      saves.push(form.get('source_media_id'))
      return route.fulfill({ json: { asset_id: 1, revision_id: 2 } })
    })
    const field = page.getByRole('textbox', { name: 'Title' })
    const save = page.getByTestId('editor-save').getByRole('button', { name: 'Save', exact: true })
    await field.fill('Goodbye', { timeout: 5000 })
    const failed = page.waitForResponse(response => response.url().endsWith('/print-base'))
    if (leave) await page.evaluate(() => window.showEditor(false))
    else await save.click()
    await failed
    if (leave) await page.evaluate(() => window.showEditor(true))
    await expect(page.getByText('Render failed. Choose Save to retry.')).toBeVisible()
    await expect(field).toHaveValue('Goodbye')
    await expect(page.getByLabel('Unsaved edits')).toBeVisible()
    await expect(page.getByText('Saved', { exact: true })).toHaveCount(0)
    assert.deepEqual(saves, [])
    if (leave) {
      await page.evaluate(() => window.remountEditor())
      await expect(field).toHaveValue('Goodbye')
      await expect(page.getByLabel('Unsaved edits')).toBeVisible()
      await expect(page.getByText('Print changes were not saved. Choose Save to retry.')).toBeVisible()
    }
    fail = false
    await save.click()
    await expect(page.getByText('Saved', { exact: true })).toBeVisible()
    assert.deepEqual(saves, ['2'])
    await expect(page.getByLabel('Unsaved edits')).toHaveCount(0)
    assert.deepEqual(errors, [])
  })
}

test('edited Print exports the saved version and explains how to recover from edge edits', async t => {
  const { page, errors } = await fixture(t)
  const requests = []
  await page.route('**/2/scalable-export', route => {
    requests.push(route.request().postDataJSON())
    return route.fulfill({ status: 400, json: { detail: 'Edits reach the edge. Choose None for bleed.' } })
  })
  await page.evaluate(() => window.exportPrint())
  await page.getByText('Press-ready PDF').click({ timeout: 5000 })
  await expect(page.getByText(/Saved pixels · 120 DPI/)).toBeVisible()
  await page.getByRole('button', { name: 'Download' }).click()
  await expect(page.getByRole('alert')).toContainText('Choose None for bleed')
  assert.deepEqual(requests, [{ format: 'print-pdf', bleed: 0.125, crop_marks: true }])
  assert.deepEqual(errors, [])
})

test('a late Print render from a disposed editor cannot clear a newer draft', async t => {
  const { page, errors } = await fixture(t, { print: true })
  const field = page.getByRole('textbox', { name: 'Title' })
  const save = page.getByTestId('editor-save').getByRole('button', { name: 'Save', exact: true })
  const old = Promise.withResolvers()
  await page.route('**/print-base', route => {
    if (route.request().postDataJSON().props.title === 'First') return old.resolve(route)
    return route.fulfill({ status: 422, json: { detail: 'Render failed.' } })
  })
  await field.fill('First')
  await save.click()
  const held = await old.promise
  await page.evaluate(() => window.remountEditor())
  await expect(field).toHaveValue('First')
  await field.fill('Second')
  await save.click()
  await expect(page.getByText('Render failed. Choose Save to retry.')).toBeVisible()
  const finished = page.waitForResponse(r => r.url().endsWith('/print-base') && r.ok())
  await held.fulfill({ json: { media_id: 2, file_hash: 'first' } })
  await (await finished).finished()
  await page.evaluate(() => window.remountEditor())
  await expect(field).toHaveValue('Second')
  assert.deepEqual(errors, [])
})
