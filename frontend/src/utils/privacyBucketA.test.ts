import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

import { formatConsoleArg, redactSensitiveText } from './consoleRedaction.js'
import { evictSlideshowCaches } from './slideshowEviction.ts'
import {
  evictDeletedMediaFromToolState,
  extractDeletionIds,
} from './toolMediaEviction.ts'

// ---------------------------------------------------------------------------
// A7: Console bridge redaction & non-serialization of objects
// ---------------------------------------------------------------------------

test('A7: formatConsoleArg never JSON-serializes objects or arrays containing prompts/secrets', () => {
  const secretObj = {
    prompt: 'ultra secret portrait prompt',
    path: '/private/sample-media/photo.png',
    nested: { pin: '9999' },
  }
  const formattedObj = formatConsoleArg(secretObj)
  assert.equal(formattedObj, '[Object]')
  assert.ok(!formattedObj.includes('ultra secret'))
  assert.ok(!formattedObj.includes('9999'))

  const formattedArr = formatConsoleArg([secretObj, 'secret'])
  assert.equal(formattedArr, '[Array(2)]')
  assert.ok(!formattedArr.includes('secret'))

  class CustomPayload {
    prompt = 'do not leak'
  }
  assert.equal(formatConsoleArg(new CustomPayload()), '[CustomPayload]')
  assert.equal(formatConsoleArg(null), 'null')
  assert.equal(formatConsoleArg(undefined), 'undefined')
})

test('A7: redactSensitiveText and formatConsoleArg redact sensitive URL query parameters', () => {
  const url = 'http://localhost:8000/api/media?pin=4321&prompt_query=secret+prompt&similar_to_text=private+face&q=hidden&source_path=/sample-media/a.png&limit=50'
  const redacted = redactSensitiveText(url)
  assert.ok(!redacted.includes('4321'))
  assert.ok(!redacted.includes('secret+prompt'))
  assert.ok(!redacted.includes('private+face'))
  assert.ok(!redacted.includes('hidden'))
  assert.ok(!redacted.includes('/sample-media/a.png'))
  assert.ok(redacted.includes('pin=[redacted]'))
  assert.ok(redacted.includes('prompt_query=[redacted]'))
  assert.ok(redacted.includes('similar_to_text=[redacted]'))
  assert.ok(redacted.includes('q=[redacted]'))
  assert.ok(redacted.includes('source_path=[redacted]'))
  assert.ok(redacted.includes('limit=50'))

  const err = new Error(`Failed loading ${url}`)
  const errOut = formatConsoleArg(err)
  assert.ok(!errOut.includes('4321'))
  assert.ok(!errOut.includes('secret+prompt'))
  assert.ok(errOut.includes('pin=[redacted]'))
})

test('A7: consoleBridge only forwards warn and error levels without JSON.stringify', () => {
  const bridgeSrc = readFileSync(new URL('../consoleBridge.js', import.meta.url), 'utf8')
  assert.match(bridgeSrc, /forwardedLevels\s*=\s*\[\s*'warn'\s*,\s*'error'\s*\]/)
  assert.ok(!bridgeSrc.includes('JSON.stringify'))
})

test('A7: apiConfig emits startup health check status to native desktop log for packaged smoke checks', () => {
  const apiConfigSrc = readFileSync(new URL('../apiConfig.js', import.meta.url), 'utf8')
  assert.match(apiConfigSrc, /\[apiConfig\] Health check response: \$\{response\.status\}/)
  assert.match(apiConfigSrc, /desktop\.log\('info',\s*message\)/)
})

// ---------------------------------------------------------------------------
// A8: SlideshowMode complete in-memory cache eviction
// ---------------------------------------------------------------------------

test('A8: evictSlideshowCaches purges deleted entries from all 8 caches while preserving others', () => {
  const victim = { id: 10, asset_id: 10, media_id: 100, file_hash: 'deadbeefhash' }
  const survivor = { id: 20, asset_id: 20, media_id: 200, file_hash: 'keepalivehash' }
  const unseenVictim = { id: 30, asset_id: 30, media_id: 300, file_hash: 'offscreenhash' }

  const evictedUrls: string[] = []
  const decodedImageCache = new Map<string, { cancel?: () => void }>([
    ['/api/media/100?hash=deadbeefhash', {}],
    ['/api/media/200?hash=keepalivehash', {}],
    ['/api/thumbnails/300', {}],
  ])
  const warmedVideoCache = new Map<string, unknown>([
    ['deadbeefhash', { src: 'v1' }],
    ['keepalivehash', { src: 'v2' }],
  ])
  const reconciledAssetHeads = new Map<number, unknown>([
    [10, { rev: 1 }],
    [20, { rev: 2 }],
    [30, { rev: 3 }],
  ])

  const target = {
    itemsCache: { value: new Map([[0, victim], [1, survivor]]) },
    metadataCache: {
      value: new Map([
        ['10:100', { prompt: 'secret 1' }],
        ['20:200', { prompt: 'keep' }],
        ['30:300', { prompt: 'secret 2' }],
      ]),
    },
    decodedImageCache,
    evictDecodedImage: (url: string) => {
      evictedUrls.push(url)
      decodedImageCache.delete(url)
    },
    warmedVideoCache,
    assetHeadOverrides: {
      value: new Map([
        [10, victim],
        [20, survivor],
        [30, unseenVictim],
      ]),
    },
    reconciledAssetHeads,
    directItemUpdates: {
      value: new Map([
        [10, { name: 'old' }],
        [20, { name: 'keep' }],
        [30, { name: 'offscreen' }],
      ]),
    },
    sourceViewStack: {
      value: [
        { item: victim, returnToIndex: 0 },
        { item: survivor, returnToIndex: 1 },
      ],
    },
    displayItem: { value: victim },
    itemIdentity: (item: any) => item?.asset_id ?? item?.id ?? null,
    itemPayloadId: (item: any) => item?.media_id ?? item?.id ?? null,
  }

  // Delete victim by identity (10) and unseenVictim by payload ID (300)
  evictSlideshowCaches(target, new Set([10]), new Set([300]))

  // 1. itemsCache
  assert.deepEqual([...target.itemsCache.value.keys()], [1])
  // 2. metadataCache
  assert.deepEqual([...target.metadataCache.value.keys()], ['20:200'])
  // 3. decodedImageCache
  assert.deepEqual([...decodedImageCache.keys()], ['/api/media/200?hash=keepalivehash'])
  assert.equal(evictedUrls.length, 2)
  // 4. warmedVideoCache
  assert.deepEqual([...warmedVideoCache.keys()], ['keepalivehash'])
  // 5. assetHeadOverrides
  assert.deepEqual([...target.assetHeadOverrides.value.keys()], [20])
  // 6. reconciledAssetHeads
  assert.deepEqual([...reconciledAssetHeads.keys()], [20])
  // 7. directItemUpdates
  assert.deepEqual([...target.directItemUpdates.value.keys()], [20])
  // 8. sourceViewStack
  assert.equal(target.sourceViewStack.value.length, 1)
  assert.equal(target.sourceViewStack.value[0].item.id, 20)
})

// ---------------------------------------------------------------------------
// A8: Active tool state eviction
// ---------------------------------------------------------------------------

test('A8: extractDeletionIds normalizes single and bulk deletion payloads', () => {
  assert.deepEqual(extractDeletionIds({ media_id: 5 }), { mediaIds: [5], assetIds: [] })
  assert.deepEqual(extractDeletionIds({ media_ids: [1, '2', 2], asset_ids: [9] }), {
    mediaIds: [1, 2],
    assetIds: [9],
  })
  assert.deepEqual(extractDeletionIds({ asset: { id: 42 } }), { mediaIds: [], assetIds: [42] })
})

test('A8: evictDeletedMediaFromToolState clears all matching media/asset references and reports mask slots', () => {
  const target = {
    globalPrefs: {
      inputImages: [
        { mediaId: 101, assetId: 11, path: '/sample-media/a.png' },
        { mediaId: 102, assetId: 12, path: '/sample-media/b.png' },
        { mediaId: 103, assetId: 13, path: '/sample-media/c.png' },
      ],
      inpaintRefImages: [
        { mediaId: 101, path: '/sample-media/a.png' },
        { mediaId: 200, path: '/sample-media/keep.png' },
      ],
      inputVideos: [{ media_id: 101, path: '/sample-media/v.mp4' }],
      inputAudios: [{ asset_id: 13, path: '/sample-media/a.wav' }],
    },
    videoImages: {
      startImage: { mediaId: 101, path: '/sample-media/a.png' },
      endImage: { mediaId: 200, path: '/sample-media/keep.png' },
    },
    remixSource: { value: { mediaId: 101, prompt: 'secret remix' } },
    dismissedRemix: { value: { assetId: 13, prompt: 'dismissed secret' } },
  }

  const res = evictDeletedMediaFromToolState(target, { mediaIds: [101], assetIds: [13] })

  assert.equal(res.changed, true)
  assert.equal(res.globalPrefsChanged, true)
  assert.deepEqual(res.removedInputImageIndices, [0, 2])
  assert.equal(res.inpaintSourceRemoved, true)
  assert.equal(res.previousInputImageCount, 3)
  assert.equal(res.survivingInputImageCount, 1)

  assert.deepEqual(target.globalPrefs.inputImages.map((i: any) => i.mediaId), [102])
  assert.deepEqual(target.globalPrefs.inpaintRefImages.map((i: any) => i.mediaId), [200])
  assert.deepEqual(target.globalPrefs.inputVideos, [])
  assert.deepEqual(target.globalPrefs.inputAudios, [])
  assert.equal(target.videoImages.startImage, null)
  assert.equal(target.videoImages.endImage.mediaId, 200)
  assert.equal(target.remixSource.value, null)
  assert.equal(target.dismissedRemix.value, null)
})
