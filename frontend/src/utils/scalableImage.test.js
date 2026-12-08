import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

import {
  SCALABLE_SOURCE_FORMAT,
  SCALABLE_INTERNAL_PREFIX,
  SCALABLE_MAX_EDGE,
  SCALABLE_WEBP_MAX_EDGE,
  SCALABLE_MAX_PIXELS,
  maxEdgeForFormat,
  getScalableSource,
  isScalableImage,
  isScalableInternalSidecar,
  formatPhysicalSize,
  computeScalableDimensions,
  validateScalableExportSize,
  pickDefaultScalableSizeMode,
} from './scalableImage.js'

const __dirname = dirname(fileURLToPath(import.meta.url))

const physicalMedia = {
  id: 101,
  width: 750,
  height: 1050,
  sidecars: [
    {
      format: SCALABLE_SOURCE_FORMAT,
      status: 'available',
      program_name: 'invite',
      physical: true,
      document_width: 360,
      document_height: 504,
      inch: 72,
      default_dpi: 150,
    },
    {
      format: `${SCALABLE_INTERNAL_PREFIX}font`,
      status: 'available',
      filename: 'Custom.ttf',
    },
  ],
}

const unitlessMedia = {
  id: 102,
  width: 1280,
  height: 640,
  sidecars: [
    {
      format: SCALABLE_SOURCE_FORMAT,
      status: 'available',
      program_name: 'banner',
      physical: false,
      document_width: 400,
      document_height: 200,
    },
  ],
}

test('detects Scalable Images and identifies internal sidecars', () => {
  assert.equal(isScalableImage(physicalMedia), true)
  assert.equal(isScalableImage(unitlessMedia), true)
  assert.equal(isScalableImage({ id: 1, sidecars: [] }), false)
  assert.equal(isScalableImage({ id: 2, sidecars: [{ format: SCALABLE_SOURCE_FORMAT, status: 'unavailable' }] }), false)

  const src = getScalableSource(physicalMedia)
  assert.equal(src.physical, true)
  assert.equal(src.document_width, 360)
  assert.equal(src.document_height, 504)
  assert.equal(src.default_dpi, 150)

  assert.equal(isScalableInternalSidecar({ format: SCALABLE_SOURCE_FORMAT }), true)
  assert.equal(isScalableInternalSidecar({ format: `${SCALABLE_INTERNAL_PREFIX}font` }), true)
  assert.equal(isScalableInternalSidecar({ format: 'unrelated.companion' }), false)
})

test('formats physical dimensions cleanly in inches', () => {
  assert.equal(formatPhysicalSize(getScalableSource(physicalMedia)), '5 × 7 in')
  assert.equal(formatPhysicalSize({ physical: true, document_width: 252, document_height: 144, inch: 72 }), '3.5 × 2 in')
  assert.equal(formatPhysicalSize({ physical: true, document_width: 612, document_height: 792, inch: 72 }), '8.5 × 11 in')
  assert.equal(formatPhysicalSize(getScalableSource(unitlessMedia)), '')
  assert.equal(formatPhysicalSize(null), '')
})

test('computes target export pixels for physical DPI, scale multiplier, and custom width', () => {
  const phys = getScalableSource(physicalMedia)
  assert.deepEqual(computeScalableDimensions(phys, { mode: 'dpi', dpi: 300 }), { width: 1500, height: 2100, dpi: 300 })
  assert.deepEqual(computeScalableDimensions(phys, { mode: 'dpi', dpi: 72 }), { width: 360, height: 504, dpi: 72 })
  assert.deepEqual(computeScalableDimensions(phys, { mode: 'custom', customWidth: 1000 }), { width: 1000, height: 1400, dpi: 200 })

  const unitless = getScalableSource(unitlessMedia)
  assert.deepEqual(
    computeScalableDimensions(unitless, { mode: 'scale', scale: 2, baseWidth: 1280, baseHeight: 640 }),
    { width: 2560, height: 1280, dpi: null },
  )
  assert.deepEqual(
    computeScalableDimensions(unitless, { mode: 'scale', scale: 3, baseWidth: 1280, baseHeight: 640 }),
    { width: 3840, height: 1920, dpi: null },
  )
  assert.deepEqual(
    computeScalableDimensions(unitless, { mode: 'custom', customWidth: 1600, baseWidth: 1280, baseHeight: 640 }),
    { width: 1600, height: 800, dpi: null },
  )
})

test('validates backend export pixel and edge caps for large posters and custom sizes', () => {
  assert.equal(SCALABLE_MAX_EDGE, 16384)
  assert.equal(SCALABLE_MAX_PIXELS, 100_000_000)

  // 18x24 in poster: 300 DPI (5400x7200 = 38.9 MP) is valid; 600 DPI (10800x14400 = 155.5 MP) exceeds 100 MP
  const poster = { physical: true, document_width: 18 * 72, document_height: 24 * 72, inch: 72 }
  const at300 = computeScalableDimensions(poster, { mode: 'dpi', dpi: 300 })
  assert.deepEqual(at300, { width: 5400, height: 7200, dpi: 300 })
  assert.equal(validateScalableExportSize(at300.width, at300.height).valid, true)

  const at600 = computeScalableDimensions(poster, { mode: 'dpi', dpi: 600 })
  assert.deepEqual(at600, { width: 10800, height: 14400, dpi: 600 })
  const check600 = validateScalableExportSize(at600.width, at600.height)
  assert.equal(check600.valid, false)
  assert.match(check600.error, /100 MP/i)
  assert.equal(pickDefaultScalableSizeMode(poster), '300')

  // 40x60 in billboard: 300 DPI exceeds 16384 px & 100 MP; defaults down to 150 DPI (6000x9000 = 54 MP)
  const billboard = { physical: true, document_width: 40 * 72, document_height: 60 * 72, inch: 72 }
  assert.equal(pickDefaultScalableSizeMode(billboard), '150')

  // Edge cap check & minimum width check
  assert.equal(SCALABLE_WEBP_MAX_EDGE, 16383)
  assert.equal(maxEdgeForFormat('png'), 16384)
  assert.equal(maxEdgeForFormat('jpeg'), 16384)
  assert.equal(maxEdgeForFormat('webp'), 16383)
  assert.equal(validateScalableExportSize(16384, 100, { format: 'png' }).valid, true)
  assert.equal(validateScalableExportSize(16383, 100, { format: 'webp' }).valid, true)
  const webpOver = validateScalableExportSize(16384, 100, { format: 'webp' })
  assert.equal(webpOver.valid, false)
  assert.match(webpOver.error, /16,383/)
  assert.equal(validateScalableExportSize(20000, 1000).valid, false)
  assert.match(validateScalableExportSize(20000, 1000).error, /16,384/)
  assert.equal(validateScalableExportSize(8, 8).valid, false)
  assert.deepEqual(computeScalableDimensions(poster, { mode: 'custom', customWidth: '' }), { width: 0, height: 0, dpi: null })
})

test('user-facing components never mention doodla', () => {
  for (const rel of ['../components/ExportModal.vue', '../components/SlideshowInfoPanel.vue']) {
    const content = readFileSync(resolve(__dirname, rel), 'utf8')
    assert.equal(/\bdoodla\b/i.test(content), false, `${rel} must not contain user-facing word "doodla"`)
  }
})

test('an edited print shows its print\'s controls summary', () => {
  const edits = { format: 'scalable_image.edits', status: 'available', props_schema: { ground: {} }, print_media_id: 4 }
  assert.equal(getScalableSource({ sidecars: [edits] }), edits)
  const own = { format: 'scalable_image.source', status: 'available' }
  assert.equal(getScalableSource({ sidecars: [edits, own] }), own)
  assert.equal(getScalableSource({ sidecars: [{ ...edits, status: 'unavailable' }] }), null)
})
