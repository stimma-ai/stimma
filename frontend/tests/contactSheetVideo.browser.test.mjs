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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/contactSheetVideo.ts', import.meta.url)), name: 'ContactSheetVideoTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

// Every clip is really 180x320. The recorded size is missing, sideways, or right.
const recorded = { 1: [0, 0], 2: [320, 180], 3: [180, 320], 4: [0, 0], 5: [0, 0] }
const html = `
  <stimma-media-group id="g" layout="rows"><stimma-media id="t1" ref="media:1"></stimma-media><stimma-media id="t2" ref="media:2"></stimma-media><stimma-media id="t3" ref="media:3"></stimma-media></stimma-media-group>
  <stimma-media id="t4" ref="media:4"></stimma-media>
  <stimma-media-group id="u" layout="uniform" aspect="16/9"><stimma-media id="t5" ref="media:5"></stimma-media></stimma-media-group>`

test('a portrait video keeps its shape on the sheet, and plays exactly over its poster', { timeout: 30000 }, async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1000, height: 1000 } })
  let video
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
    if (url.pathname.includes('thumbnail')) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="180" height="320"><rect width="180" height="320" fill="teal"/><circle cx="90" cy="60" r="40" fill="white"/></svg>' })
    if (url.pathname.endsWith('/file')) return route.fulfill({ contentType: 'video/webm', body: video })
    if (url.pathname.includes('markers')) return route.fulfill({ json: [] })
    if (url.pathname.includes('/50')) {
      return route.fulfill({ json: { type: 'contact_sheet', version: 1, title: 'Clips', asset_id: null, html,
        members: Object.fromEntries(Object.entries(recorded).map(([id, [width, height]]) => [id, { media_id: Number(id), asset_id: null, file_hash: `clip${id}`, file_path: null, file_format: 'webm', width, height, duration: 1, has_alpha: false }])) } })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('http://sheet-video.test/')
  video = Buffer.from(await page.evaluate(async () => {
    const canvas = document.createElement('canvas'); canvas.width = 180; canvas.height = 320
    const context = canvas.getContext('2d')
    const recorder = new MediaRecorder(canvas.captureStream(10), { mimeType: 'video/webm;codecs=vp8' })
    const chunks = []
    const done = new Promise(resolve => { recorder.ondataavailable = e => chunks.push(e.data); recorder.onstop = resolve })
    const draw = setInterval(() => { context.fillStyle = 'orange'; context.fillRect(0, 0, 180, 320); context.fillStyle = 'white'; context.beginPath(); context.arc(90, 60, 40, 0, 7); context.fill() }, 40)
    recorder.start(); await new Promise(resolve => setTimeout(resolve, 800)); recorder.stop(); await done; clearInterval(draw)
    return [...new Uint8Array(await new Blob(chunks).arrayBuffer())]
  }))
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })

  const shape = async id => { const box = await page.locator(`[data-kid="${id}"] [role="button"]`).boundingBox(); return box.width / box.height }
  for (const id of ['t1', 't2', 't3', 't4']) await expect.poll(() => shape(id), { message: `${id} is portrait` }).toBeCloseTo(180 / 320, 1)
  await expect.poll(() => shape('t5')).toBeCloseTo(16 / 9, 1)

  for (const id of ['t1', 't2', 't4', 't5']) {
    const tile = page.locator(`[data-kid="${id}"]`)
    await tile.locator('[role="button"]').hover()
    const clip = tile.locator('video')
    await expect.poll(() => clip.evaluate(v => v.videoWidth)).toBe(180)
    // Where the pixels land, not just the element: the video covers its poster.
    const drawn = await tile.evaluate(el => {
      const rect = (node, w, h) => {
        const box = node.getBoundingClientRect()
        const fit = getComputedStyle(node).objectFit
        const scale = fit === 'fill' ? null : Math[fit === 'cover' ? 'max' : 'min'](box.width / w, box.height / h)
        const [dw, dh] = scale ? [w * scale, h * scale] : [box.width, box.height]
        return [box.x + (box.width - dw) / 2, box.y + (box.height - dh) / 2, dw, dh]
      }
      const img = el.querySelector('img'), v = el.querySelector('video')
      return { img: rect(img, img.naturalWidth, img.naturalHeight), video: rect(v, v.videoWidth, v.videoHeight) }
    })
    drawn.img.forEach((value, i) => assert.ok(Math.abs(value - drawn.video[i]) < 2, `${id}: ${JSON.stringify(drawn)}`))
  }
})
