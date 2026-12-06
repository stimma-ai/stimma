// Stepping through a chat's results loads like the slideshow: hash-keyed tiers
// the media cache can keep, neighbors warmed ahead, and a warm picture painted
// in the same frame with no skeleton or fade.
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
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatMediaMenus.ts', import.meta.url)), name: 'ChatImageLoadingTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=', 'base64')

// Large enough that the screen tier is a real variant and the thumb a real step.
const media = id => ({ id, file_format: 'png', file_hash: `hash${id}`, width: 4000, height: 3000, file_size: 8_000_000, filename: `m${id}.png` })

async function fixture(t, { hold = null } = {}) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } })
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  const images = []
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<html><body><div id="app"></div></body></html>' })
    if (path.includes('thumbnail') || path.endsWith('/file') || path.includes('/variant/')) {
      images.push(path + url.search)
      // A held picture never arrives.
      if (hold && path.includes(hold)) return

      return route.fulfill({ contentType: 'image/png', body: png })
    }
    const match = path.match(/\/media\/(\d+)$/)
    if (match) return route.fulfill({ json: media(Number(match[1])) })
    if (/markers|collections|projects|tools|chats|flows/.test(path)) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://chat-image-loading.test/?surface=collection&view=preview&count=6')
  for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  return { page, images }
}

const heroImg = page => page.getByTestId('media-collection-hero').locator('img').first()
const screenOf = id => `/media/by-hash/hash${id}/variant/screen`

test('the open picture loads by hash, thumb then screen, never the original by id', async t => {
  const { page, images } = await fixture(t)
  await expect(heroImg(page)).toHaveAttribute('src', new RegExp(screenOf(101)))
  const heroLoads = images.filter(src => !/size=(128|256)\b/.test(src))
  assert.ok(heroLoads.length > 0)
  for (const src of heroLoads) assert.match(src, /by-hash\/hash\d+\/|\/thumbnail\/hash\d+\?/, `${src} is not hash-keyed`)
})

test('the pictures either side are warmed, and stepping never shows an empty frame', async t => {
  const { page, images } = await fixture(t)
  await expect(heroImg(page)).toHaveAttribute('src', new RegExp(screenOf(101)))
  await expect.poll(() => images.some(src => src.includes(screenOf(102)))).toBe(true)
  await expect.poll(() => images.some(src => src.includes(screenOf(103)))).toBe(true)
  await expect.poll(() => heroImg(page).evaluate(img => getComputedStyle(img).opacity)).toBe('1')
  const before = images.length

  await page.getByTestId('media-collection').locator('[data-tile="0"]').first().focus()
  // Sample every frame after the key: the hero must never be blank (no
  // skeleton, never transparent), and the warm picture lands within a few.
  const frames = await page.evaluate(() => new Promise(resolve => {
    const frames = []
    document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }))
    const sample = () => {
      const hero = document.querySelector('[data-testid="media-collection-hero"]')
      const img = hero.querySelector('img')
      frames.push({
        src: img?.getAttribute('src') || '',
        opacity: img ? getComputedStyle(img).opacity : null,
        skeleton: !!hero.querySelector('.animate-pulse'),
      })
      if (frames.length < 20) requestAnimationFrame(sample)
      else resolve(frames)
    }
    requestAnimationFrame(sample)
  }))
  for (const frame of frames) {
    assert.equal(frame.skeleton, false, JSON.stringify(frame))
    assert.equal(frame.opacity, '1', JSON.stringify(frame))
  }
  const landed = frames.findIndex(frame => frame.src.includes(screenOf(102)))
  assert.ok(landed !== -1 && landed <= 5, `landed on frame ${landed}`)
  assert.ok(frames.slice(landed).every(frame => frame.src.includes(screenOf(102))))
  // A warm picture goes straight to its sharp tier: no thumbnail step.
  assert.deepEqual(images.slice(before).filter(src => src.includes('thumbnail/hash102')), [])
})

test('stepping back before the next picture arrives keeps the one on screen', async t => {
  const { page } = await fixture(t, { hold: 'hash102' })
  await expect(heroImg(page)).toHaveAttribute('src', new RegExp(screenOf(101)))
  await expect.poll(() => heroImg(page).evaluate(img => getComputedStyle(img).opacity)).toBe('1')
  const tile = page.getByTestId('media-collection').locator('[data-tile="0"]').first()
  await tile.focus()
  await page.keyboard.press('ArrowRight')
  await page.keyboard.press('ArrowLeft')
  await page.waitForTimeout(300)
  const hero = page.getByTestId('media-collection-hero')
  await expect(heroImg(page)).toHaveAttribute('src', new RegExp(screenOf(101)))
  assert.equal(await heroImg(page).evaluate(img => getComputedStyle(img).opacity), '1')
  assert.equal(await hero.locator('.animate-pulse').count(), 0)
})

async function holdOnB(t) {
  const { page } = await fixture(t, { hold: 'hash102' })
  await expect(heroImg(page)).toHaveAttribute('src', new RegExp(screenOf(101)))
  await expect.poll(() => heroImg(page).evaluate(img => getComputedStyle(img).opacity)).toBe('1')
  await page.getByTestId('media-collection').locator('[data-tile="0"]').first().focus()
  await page.keyboard.press('ArrowRight')
  // A stays on screen while B is pending.
  await expect(page.getByTestId('media-collection-hero').locator('[data-swap-pending]')).toHaveCount(1)
  return page
}

test('while the next picture loads, the one still shown offers no menu for it', async t => {
  const page = await holdOnB(t)
  await heroImg(page).click({ button: 'right' })
  assert.equal(await page.evaluate(() => window.chatMenus.menu.state.value.visible), false)
})

test('a picture held on screen leaves at once when it is deleted or the profile locks', async t => {
  const page = await holdOnB(t)
  const shownA = p => p.getByTestId('media-collection-hero').locator('img[src*="hash101"]')
  await page.evaluate(() => window.chatMenus.evictDecodedImageHashes(['hash101']))
  await expect(shownA(page)).toHaveCount(0)

  const relocked = await holdOnB(t)
  await relocked.evaluate(() => window.dispatchEvent(new CustomEvent('pin-auto-locked')))
  await expect(shownA(relocked)).toHaveCount(0)
  assert.deepEqual(await relocked.evaluate(() => window.chatMenus.decodedImageUrls()), [])
})
