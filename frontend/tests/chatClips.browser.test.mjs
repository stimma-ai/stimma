import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Clips in chat play where they stand, and in a question only Choose answers.
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatClips.ts', import.meta.url)), name: 'ChatClipsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

// Eight seconds of silence, 8 kHz mono: media 1-9 are audio.
function wav(seconds = 8) {
  const data = Buffer.alloc(seconds * 8000, 128)
  const head = Buffer.alloc(44)
  head.write('RIFF', 0); head.writeUInt32LE(36 + data.length, 4); head.write('WAVEfmt ', 8)
  head.writeUInt32LE(16, 16); head.writeUInt16LE(1, 20); head.writeUInt16LE(1, 22)
  head.writeUInt32LE(8000, 24); head.writeUInt32LE(8000, 28); head.writeUInt16LE(1, 32); head.writeUInt16LE(8, 34)
  head.write('data', 36); head.writeUInt32LE(data.length, 40)
  return Buffer.concat([head, data])
}
const formatOf = id => (id < 10 ? 'wav' : id < 20 ? 'webm' : 'png')
const facts = id => ({ id, asset_id: id, file_hash: `hash-${id}`, file_format: formatOf(id), width: id < 10 ? 0 : 320, height: id < 10 ? 0 : 180, duration: id < 20 ? 8 : null })

async function open(t, query, { phone = false, unknown = false } = {}) {
  const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] })
  t.after(() => browser.close())
  const page = await browser.newPage(phone ? { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true } : { viewport: { width: 900, height: 900 } })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  let video = Buffer.alloc(0)
  await page.route('**/*', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<html data-theme="dark"><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body><div id="app"></div></body></html>' })
    if (path.endsWith('/file')) {
      const isVideo = Number(path.match(/(\d+)\/file$/)?.[1]) >= 10
      const body = isVideo ? video : wav()
      const from = Number(/bytes=(\d+)/.exec(request.headers().range || '')?.[1] || 0)
      return route.fulfill({ status: 206, contentType: isVideo ? 'video/webm' : 'audio/wav', body: body.subarray(from),
        headers: { 'accept-ranges': 'bytes', 'content-range': `bytes ${from}-${body.length - 1}/${body.length}` } })
    }
    if (path.includes('thumbnail')) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="teal"/></svg>' })
    if (path.includes('markers')) return route.fulfill({ json: [] })
    if (request.method() === 'POST' && path.includes('media')) {
      if (unknown) return route.fulfill({ status: 500, json: {} })
      const ids = request.postDataJSON()?.media_ids || []
      return route.fulfill({ json: { items: Object.fromEntries(ids.map(id => [id, facts(id)])) } })
    }
    const single = /\/media\/(\d+)$/.exec(path)
    return route.fulfill({ json: single ? facts(Number(single[1])) : {} })
  })
  await page.goto(`http://chat-clips.test/?${query}`)
  if (/ids=1\d/.test(query)) {
    video = Buffer.from(await page.evaluate(async () => {
      const canvas = document.createElement('canvas'); canvas.width = 320; canvas.height = 180
      const context = canvas.getContext('2d')
      const recorder = new MediaRecorder(canvas.captureStream(10), { mimeType: 'video/webm;codecs=vp8' })
      const chunks = []
      const done = new Promise(resolve => { recorder.ondataavailable = e => chunks.push(e.data); recorder.onstop = resolve })
      const draw = setInterval(() => { context.fillStyle = `rgb(0, ${Math.floor(Math.random() * 150)}, 120)`; context.fillRect(0, 0, 320, 180) }, 40)
      recorder.start(); await new Promise(resolve => setTimeout(resolve, 3000)); recorder.stop(); await done; clearInterval(draw)
      return [...new Uint8Array(await new Blob(chunks).arrayBuffer())]
    }))
  }
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  t.after(() => assert.deepEqual(errors, []))
  return page
}
const events = page => page.evaluate(() => window.clips)
const playing = page => page.evaluate(() => [...document.querySelectorAll('audio,video')].map(el => !el.paused))

test('audio options play without answering; Choose answers', { timeout: 30000 }, async t => {
  const page = await open(t, 'ids=1,2')
  const options = page.getByTestId('ask-clip-option')
  await expect(options).toHaveCount(2)
  await options.nth(0).getByRole('button', { name: 'Play Option 1' }).click()
  await expect.poll(() => playing(page)).toEqual([true, false])

  // The waveform plays from the point clicked, and takes over from the first clip.
  const wave = await options.nth(1).getByTestId('audio-clip').locator('> div').first().boundingBox()
  await page.mouse.click(wave.x + wave.width / 2, wave.y + wave.height / 2)
  await expect.poll(() => playing(page)).toEqual([false, true])
  assert.ok(await page.evaluate(() => document.querySelectorAll('audio')[1].currentTime) >= 3.5)
  await options.nth(0).getByText('Option 1').click()
  assert.deepEqual((await events(page)).answers, [])

  await options.nth(1).getByRole('button', { name: 'Choose Option 2' }).click()
  assert.deepEqual((await events(page)).answers, ['Option 2'])
  // The chosen clip can still be heard.
  await page.getByRole('button', { name: 'Play Option 2' }).click()
  await expect.poll(() => playing(page)).toEqual([true])
})

test('video options play with sound without answering; Choose answers', { timeout: 30000 }, async t => {
  const page = await open(t, 'ids=10,11')
  const options = page.getByTestId('ask-clip-option')
  await options.nth(0).getByRole('button', { name: 'Play Option 10' }).click()
  await expect.poll(() => playing(page)).toEqual([true, false])
  assert.equal(await page.evaluate(() => document.querySelector('video').muted), false)
  await options.nth(1).getByRole('button', { name: 'Play Option 11' }).click()
  await expect.poll(() => playing(page)).toEqual([false, true])
  await options.nth(1).getByRole('button', { name: 'Open full view of Option 11' }).click()
  await expect.poll(() => playing(page)).toEqual([false, false])
  assert.deepEqual(await events(page), { answers: [], opened: [11] })
  await options.nth(0).getByRole('button', { name: 'Choose Option 10' }).click()
  assert.deepEqual((await events(page)).answers, ['Option 10'])
})

test('picture options are still answered by a click on the picture', { timeout: 30000 }, async t => {
  const page = await open(t, 'ids=20,21')
  await page.getByText('Option 21').click()
  assert.deepEqual((await events(page)).answers, ['Option 21'])
})

test('shown audio is a list played in place; the full view is its own button', { timeout: 30000 }, async t => {
  const page = await open(t, 'show=1,2,3')
  const rows = page.getByTestId('audio-row')
  await expect(rows).toHaveCount(3)
  await rows.nth(1).getByRole('button', { name: 'Play Clip 2' }).click()
  await expect.poll(() => playing(page)).toEqual([false, true, false])
  assert.deepEqual((await events(page)).opened, [])
  await rows.nth(1).getByRole('button', { name: 'Open full view' }).click()
  assert.deepEqual((await events(page)).opened, [2])
})

test('grouped questions: each tab starts its own players, and the chosen clip survives a colon', { timeout: 30000 }, async t => {
  const page = await open(t, 'ids=1,2,3,4&grouped&prefix=Voice:')
  const options = page.getByTestId('ask-clip-option')
  await options.nth(0).getByRole('button', { name: /^Play/ }).click()
  await expect.poll(() => playing(page)).toEqual([true, false])
  await page.getByRole('button', { name: 'Second' }).click()
  await options.nth(0).getByRole('button', { name: 'Play Voice: 3' }).click()
  await expect.poll(() => playing(page)).toEqual([true, false])
  await options.nth(0).getByRole('button', { name: /^Choose/ }).click()
  await options.nth(1).getByRole('button', { name: 'Choose Voice: 2' }).click()
  await page.getByRole('button', { name: 'Submit answers' }).click()
  await expect(page.getByRole('button', { name: 'Play Voice: 2' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Play Voice: 3' })).toBeVisible()
})

test('an option whose type cannot be read is not answered by a click on it', { timeout: 30000 }, async t => {
  const page = await open(t, 'ids=1,2', { unknown: true })
  await page.getByText('Option 1').click()
  assert.deepEqual((await events(page)).answers, [])
  await page.getByRole('button', { name: 'Choose Option 1' }).click()
  assert.deepEqual((await events(page)).answers, ['Option 1'])
})

test('on a phone, playing an attached clip does not remove it', { timeout: 30000 }, async t => {
  const page = await open(t, 'attach=1&viewport=compact&pointer=coarse', { phone: true })
  await page.getByRole('button', { name: 'Play' }).tap()
  await expect.poll(() => playing(page)).toEqual([true])
  await page.getByRole('button', { name: 'Remove attachment' }).tap()
  await expect(page.getByTestId('audio-clip')).toHaveCount(0)
})
