import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import { zipSync, strToU8 } from 'fflate'
import config from '../vite.config.js'

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/exportDialog.ts', import.meta.url)), name: 'ExportDialogTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const script = output.find(item => item.type === 'chunk').code
const style = output.find(item => item.fileName.endsWith('.css'))?.source ?? ''

// Every item has the same name, as generated images often do. `respond`
// can hold or fail one.
async function fixture(t, { query = '', picker = true, respond = async () => null } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1100, height: 800 } })
  const exports = []
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<html data-theme="dark"><body><div id="app"></div></body></html>' })
    if (path.endsWith('/media/export')) {
      const body = request.postDataJSON()
      exports.push(body)
      const custom = await respond(body)
      return route.fulfill(custom ?? {
        contentType: 'image/png', body: `image ${body.media_ids.join()}`,
        headers: { 'content-disposition': "attachment; filename*=utf-8''f%C3%B6x.png" },
      })
    }
    return route.fulfill({ status: 404, json: {} })
  })
  // localhost counts as a secure page. The origin's private folder stands in
  // for one the user picked: same handles, no native picker.
  await page.goto(`http://localhost/${query}`)
  await page.evaluate(offered => {
    if (!offered) { delete window.showDirectoryPicker; delete Window.prototype.showDirectoryPicker; return }
    window.picks = 0
    FileSystemHandle.prototype.requestPermission = async () => 'granted'
    window.showDirectoryPicker = async () => {
      window.picks++
      return (await navigator.storage.getDirectory()).getDirectoryHandle('Fox studies', { create: true })
    }
  }, picker)
  await page.addStyleTag({ content: style })
  await page.addScriptTag({ content: script })
  await page.evaluate(() => window.openExport())
  const files = () => page.evaluate(async () => {
    const list = async (folder, prefix = '') => {
      const found = {}
      for await (const [name, handle] of folder.entries()) {
        if (handle.kind === 'directory') Object.assign(found, await list(handle, `${prefix}${name}/`))
        else found[prefix + name] = await (await handle.getFile()).text()
      }
      return found
    }
    return list(await (await navigator.storage.getDirectory()).getDirectoryHandle('Fox studies', { create: true }))
  })
  return { page, exports, files }
}

test('several images go into the picked folder one by one, and it is offered again', async t => {
  const { page, exports, files } = await fixture(t)
  await expect(page.getByRole('button', { name: 'Save to Downloads' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Export 6…' }).click()
  await expect(page.getByText('Exported 6 items to Fox studies')).toBeVisible()
  assert.deepEqual(exports.map(body => body.media_ids), [[1], [2], [3], [4], [5], [6]])
  assert.deepEqual(exports[0].options, {})
  const written = await files()
  assert.equal(Object.keys(written).length, 6)
  assert.ok(written['föx.png'] && written['föx (5).png'])
  assert.equal(new Set(Object.values(written)).size, 6)

  await page.evaluate(() => window.openExport())
  await expect(page.getByText('Fox studies', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Export 6', exact: true }).click()
  await expect.poll(async () => Object.keys(await files()).length).toBe(12)
  assert.equal(await page.evaluate(() => window.picks), 1)
})

test('the dialog closes while the export runs, and Stop keeps what is done', async t => {
  let release
  const held = new Promise(resolve => { release = resolve })
  const { page, files } = await fixture(t, { respond: async body => { if (body.media_ids[0] > 3) await held; return null } })
  await page.getByRole('button', { name: 'Export 6…' }).click()
  await expect(page.getByText('Exporting 3 of 6 to Fox studies')).toBeVisible()
  assert.equal(await page.evaluate(() => window.exportShown()), false)
  await page.getByRole('button', { name: 'Stop' }).click()
  await expect(page.getByText('Stopped. Exported 3 of 6 to Fox studies')).toBeVisible()
  release()
  assert.equal(Object.keys(await files()).length, 3)
})

test('only the files that failed are retried', async t => {
  let broken = true
  const { page, exports, files } = await fixture(t, {
    respond: async body => broken && body.media_ids[0] === 2 ? { status: 500, json: { detail: 'no' } } : null,
  })
  await page.getByRole('button', { name: 'Export 6…' }).click()
  await expect(page.getByText('Exported 5 of 6 to Fox studies')).toBeVisible()
  broken = false
  await page.getByRole('button', { name: 'Retry 1' }).click()
  await expect(page.getByText('Exported 1 item to Fox studies')).toBeVisible()
  assert.deepEqual(exports.slice(6).map(body => body.media_ids), [[2]])
  assert.equal(Object.keys(await files()).length, 6)
})

test('each failed export keeps its own Retry', async t => {
  const { page } = await fixture(t, { respond: async () => ({ status: 500, json: { detail: 'no' } }) })
  for (const [button, shown] of [['Export 6…', 1], ['Export 6', 2]]) {
    await page.getByRole('button', { name: button, exact: true }).click()
    await expect(page.getByRole('button', { name: 'Retry 6' })).toHaveCount(shown)
    await page.evaluate(() => window.openExport())
  }
})

test('two exports into one folder at once keep every file', async t => {
  let release
  const held = new Promise(resolve => { release = resolve })
  const { page, files } = await fixture(t, { respond: async () => { await held; return null } })
  await page.getByRole('button', { name: 'Export 6…' }).click()
  await expect.poll(() => page.evaluate(() => window.exportShown())).toBe(false)
  await page.evaluate(() => window.openExport())
  await page.getByRole('button', { name: 'Export 6', exact: true }).click()
  await expect.poll(() => page.evaluate(() => window.exportShown())).toBe(false)
  release()
  await expect.poll(async () => Object.keys(await files()).length).toBe(12)
})

test('an item that is a folder of files arrives as a folder', async t => {
  const archive = Buffer.from(zipSync({ 'Poster.stimmalayout/index.html': strToU8('page'), 'Poster.stimmalayout/img/a.png': strToU8('a') }))
  const { page, files } = await fixture(t, { query: '?items=2&format=stimmalayout', respond: async () => ({ contentType: 'application/zip', body: archive }) })
  await page.getByRole('button', { name: 'Export 2…' }).click()
  await expect(page.getByText('Exported 2 items to Fox studies')).toBeVisible()
  assert.deepEqual(Object.keys(await files()).sort(), [
    'Poster.stimmalayout (1)/img/a.png', 'Poster.stimmalayout (1)/index.html',
    'Poster.stimmalayout/img/a.png', 'Poster.stimmalayout/index.html',
  ])
})

test('a zip is one request, and the only choice without a folder picker', async t => {
  const { page, exports } = await fixture(t, { picker: false })
  await expect(page.getByText('Save to')).toHaveCount(0)
  const download = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Download 6' }).click()
  await download
  assert.deepEqual(exports.map(body => body.media_ids), [[1, 2, 3, 4, 5, 6]])
})
