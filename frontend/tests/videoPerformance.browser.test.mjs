import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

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
      entry: fileURLToPath(new URL('./fixtures/videoPerformance.ts', import.meta.url)),
      name: 'VideoPerformanceTest',
      formats: ['iife'],
    },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

test('80-video chat caps active decoders, coalesces metadata, and suspends behind slideshow', { timeout: 30000 }, async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))

  const counts = {
    batchMedia: 0,
    singleMedia: 0,
    batchMarkers: 0,
    videoInfo: [],
    videoFiles: 0,
  }
  let videoBytes

  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/') {
      return route.fulfill({
        contentType: 'text/html',
        body: '<html><body style="margin:0"><div id="app"></div></body></html>',
      })
    }
    if (path === '/api/media/batch-get') {
      counts.batchMedia++
      const body = route.request().postDataJSON() || {}
      const items = {}
      for (const id of body.media_ids || []) {
        items[String(id)] = {
          id,
          file_hash: `hash${String(id).padStart(60, '0')}`,
          file_format: 'webm',
          width: 320,
          height: 180,
          file_size: 1024 * 200,
        }
      }
      return route.fulfill({ json: { items } })
    }
    if (/\/media\/\d+$/.test(path)) {
      counts.singleMedia++
      const id = Number(path.split('/').at(-1))
      return route.fulfill({
        json: {
          id,
          file_hash: `hash${String(id).padStart(60, '0')}`,
          file_format: 'webm',
          width: 320,
          height: 180,
          file_size: 1024 * 200,
        },
      })
    }
    if (path === '/api/media/markers/batch-get') {
      counts.batchMarkers++
      const ids = route.request().postDataJSON() || []
      const res = {}
      for (const id of ids) res[String(id)] = []
      return route.fulfill({ json: res })
    }
    if (path === '/api/markers') return route.fulfill({ json: [] })
    if (path === '/api/generate/video-info') {
      counts.videoInfo.push(url.searchParams.get('source_path'))
      return route.fulfill({ json: { fps: 24, duration: 5 } })
    }
    if (path.endsWith('/file')) {
      counts.videoFiles++
      return route.fulfill({ contentType: 'video/webm', body: videoBytes })
    }
    if (path.includes('thumbnail')) {
      return route.fulfill({
        contentType: 'image/svg+xml',
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#222"/></svg>',
      })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://video-perf.test/')
  videoBytes = Buffer.from(await page.evaluate(async () => {
    const canvas = document.createElement('canvas')
    canvas.width = 160
    canvas.height = 90
    const ctx = canvas.getContext('2d')
    ctx.fillStyle = '#0d9488'
    ctx.fillRect(0, 0, 160, 90)
    const stream = canvas.captureStream(10)
    const recorder = new MediaRecorder(stream, { mimeType: 'video/webm;codecs=vp8' })
    const chunks = []
    const done = new Promise(resolve => {
      recorder.ondataavailable = e => chunks.push(e.data)
      recorder.onstop = resolve
    })
    recorder.start()
    await new Promise(resolve => setTimeout(resolve, 400))
    recorder.stop()
    await done
    stream.getTracks().forEach(track => track.stop())
    return [...new Uint8Array(await new Blob(chunks).arrayBuffer())]
  }))

  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) {
    await page.addStyleTag({ content: String(asset.source) })
  }
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })

  // Wait for visible ambient videos to mount, then verify strict cap (<= 2)
  // across all 80 chat video messages.
  await expect.poll(() => page.locator('[data-testid="media-collection-hero"] video').count()).toBeGreaterThan(0)
  await page.waitForTimeout(250)

  const initialVideoCount = await page.locator('[data-testid="media-collection-hero"] video').count()
  assert.ok(initialVideoCount <= 2, `expected <= 2 active chat videos, got ${initialVideoCount}`)
  assert.ok(counts.videoFiles <= 4, `expected bounded video file fetches, got ${counts.videoFiles}`)

  // All 80 chat items must coalesce into tiny batches instead of 80+80 individual requests.
  assert.equal(counts.singleMedia, 0, `expected 0 single GET /api/media/:id calls, got ${counts.singleMedia}`)
  assert.ok(counts.batchMedia >= 1 && counts.batchMedia <= 3, `expected <= 3 batch-get calls, got ${counts.batchMedia}`)
  assert.ok(counts.batchMarkers >= 1 && counts.batchMarkers <= 3, `expected <= 3 marker batch calls, got ${counts.batchMarkers}`)

  // Scroll deep into the 80-video chat: active decoders stay strictly <= 2.
  await page.locator('[data-chat-scroller]').evaluate(el => { el.scrollTop = 12000 })
  await page.waitForTimeout(300)
  const scrolledVideoCount = await page.locator('[data-testid="media-collection-hero"] video').count()
  assert.ok(scrolledVideoCount <= 2, `expected <= 2 active chat videos after scroll, got ${scrolledVideoCount}`)

  // Opening SlideshowMode immediately suspends and tears down ALL chat videos underneath.
  await page.evaluate(() => window.videoPerf.enterSlideshowMode())
  await expect(page.locator('[data-testid="media-collection-hero"] video')).toHaveCount(0)

  // Closing SlideshowMode restores visible chat video playback.
  await page.evaluate(() => window.videoPerf.exitSlideshowMode())
  await expect.poll(() => page.locator('[data-testid="media-collection-hero"] video').count()).toBeGreaterThan(0)
  assert.ok((await page.locator('[data-testid="media-collection-hero"] video').count()) <= 2)

  // Rapidly stepping across 10 videos in useVideoTransport debounces video-info
  // and stripUrl so intermediate slides fire 0 backend ffprobe/ffmpeg calls.
  await page.evaluate(async () => {
    for (let i = 1; i <= 10; i++) {
      window.videoPerf.transportPath.value = `/videos/clip-${i}.mp4`
      await new Promise(resolve => setTimeout(resolve, 25))
    }
  })
  await expect.poll(() => counts.videoInfo.length).toBe(1)
  assert.deepEqual(counts.videoInfo, ['/videos/clip-10.mp4'])

  assert.deepEqual(errors, [])
})
