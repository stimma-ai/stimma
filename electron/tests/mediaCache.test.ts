import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test, { afterEach } from 'node:test'

import {
  SurgicalMediaCache,
  clearLegacyHttpCacheOnce,
  parseCacheableMediaRequest,
} from '../src/mediaCache.ts'
import { makeScratchDir } from './scratch.mjs'

const cleanups = new Set<() => void>()

function tmpDir(): string {
  const scratch = makeScratchDir('media-cache-test-')
  cleanups.add(scratch.cleanup)
  return scratch.dir
}

afterEach(() => {
  for (const fn of cleanups) fn()
  cleanups.clear()
})

test('parseCacheableMediaRequest accepts hash-keyed media GETs and rejects Range/PIN/non-GET', () => {
  const thumb = parseCacheableMediaRequest(
    '/api/db/db_123/thumbnail/abc123def?size=256&v=14',
    'GET',
    {},
  )
  assert.ok(thumb)
  assert.equal(thumb.dbGuid, 'db_123')
  assert.equal(thumb.fileHash, 'abc123def')

  // Query param ordering normalizes to the same request key.
  const thumbReordered = parseCacheableMediaRequest(
    '/api/db/db_123/thumbnail/abc123def?v=14&size=256',
    'GET',
    {},
  )
  assert.equal(thumbReordered?.requestKey, thumb.requestKey)

  const variant = parseCacheableMediaRequest(
    '/api/db/db_123/media/by-hash/abc123def/variant/screen?v=1',
    'GET',
    {},
  )
  assert.ok(variant)
  assert.equal(variant.fileHash, 'abc123def')

  const playback = parseCacheableMediaRequest(
    '/api/db/db_123/media/by-hash/abc123def/playback/master.m3u8',
    'GET',
    {},
  )
  assert.ok(playback)

  const mse = parseCacheableMediaRequest(
    '/api/db/db_123/media/by-hash/abc123def/mse-loop/init',
    'GET',
    {},
  )
  assert.ok(mse)

  // Reject non-GET, Range, PIN credentials, non-hash routes, and traversal.
  assert.equal(parseCacheableMediaRequest('/api/db/db_123/thumbnail/abc', 'POST', {}), null)
  assert.equal(
    parseCacheableMediaRequest('/api/db/db_123/thumbnail/abc', 'GET', { range: 'bytes=0-10' }),
    null,
  )
  assert.equal(
    parseCacheableMediaRequest('/api/db/db_123/thumbnail/abc?pin=1234', 'GET', {}),
    null,
  )
  assert.equal(
    parseCacheableMediaRequest('/api/db/db_123/thumbnail/abc', 'GET', { 'x-profile-pin': '1234' }),
    null,
  )
  assert.equal(parseCacheableMediaRequest('/api/db/db_123/media/42/thumbnail', 'GET', {}), null)
  assert.equal(parseCacheableMediaRequest('/api/db/..%2Fetc/thumbnail/abc', 'GET', {}), null)
})

test('SurgicalMediaCache persists across restarts, evicts surgically by file_hash, and enforces LRU', () => {
  const dir = tmpDir()
  const cache = new SurgicalMediaCache(dir, { maxBytes: 100, maxEntryBytes: 60 })

  const thumbA = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashA?size=128', 'GET', {})!
  const variantA = parseCacheableMediaRequest(
    '/api/db/db1/media/by-hash/hashA/variant/screen',
    'GET',
    {},
  )!
  const thumbB = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashB?size=128', 'GET', {})!
  const otherDb = parseCacheableMediaRequest('/api/db/db2/thumbnail/hashA?size=128', 'GET', {})!

  assert.equal(cache.put(thumbA, { 'content-type': 'image/webp' }, Buffer.alloc(20, 1)), true)
  assert.equal(cache.put(variantA, { 'content-type': 'image/webp' }, Buffer.alloc(20, 2)), true)
  assert.equal(cache.put(thumbB, { 'content-type': 'image/webp' }, Buffer.alloc(20, 3)), true)
  assert.equal(cache.put(otherDb, { 'content-type': 'image/webp' }, Buffer.alloc(20, 4)), true)

  // Oversized single entry is rejected.
  const huge = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashHuge', 'GET', {})!
  assert.equal(cache.put(huge, { 'content-type': 'image/webp' }, Buffer.alloc(61, 9)), false)

  // Hydrate a fresh instance from disk to verify persistence across restarts.
  const reloaded = new SurgicalMediaCache(dir, { maxBytes: 100, maxEntryBytes: 60 })
  assert.deepEqual(reloaded.listCachedHashes('db1').sort(), ['hashA', 'hashB'])
  assert.deepEqual(reloaded.listCachedHashes('db2'), ['hashA'])

  const hit = reloaded.get(thumbA)
  assert.ok(hit)
  assert.equal(hit.headers['cache-control'], 'no-store')
  assert.equal(hit.headers['content-type'], 'image/webp')
  assert.equal(hit.body.length, 20)

  // Surgical eviction of hashA under db1 removes both thumbA and variantA on disk,
  // while keeping hashB in db1 and hashA in db2 untouched.
  const evicted = reloaded.evictHashes('db1', ['hashA'])
  assert.equal(evicted, 1)
  assert.equal(reloaded.get(thumbA), null)
  assert.equal(reloaded.get(variantA), null)
  assert.ok(!fs.existsSync(path.join(dir, 'db1', 'hashA')))
  assert.ok(reloaded.get(thumbB))
  assert.ok(reloaded.get(otherDb))
  assert.deepEqual(reloaded.listCachedHashes('db1'), ['hashB'])

  // LRU eviction when exceeding maxBytes (100). Current size is 40 (thumbB + otherDb).
  // Touch thumbB so otherDb is LRU.
  reloaded.get(thumbB)
  const thumbC = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashC', 'GET', {})!
  const thumbD = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashD', 'GET', {})!
  assert.equal(reloaded.put(thumbC, { 'content-type': 'image/webp' }, Buffer.alloc(40, 5)), true)
  assert.equal(reloaded.put(thumbD, { 'content-type': 'image/webp' }, Buffer.alloc(40, 6)), true)
  assert.ok(reloaded.byteSize <= 100)
  assert.equal(reloaded.get(otherDb), null)
  assert.ok(reloaded.get(thumbD))
})

test('S16: clearLegacyHttpCacheOnce clears legacy Chromium HTTP cache once and writes sentinel', async () => {
  const dir = tmpDir()
  let cleared = 0
  const clearFn = async () => {
    cleared += 1
  }

  assert.equal(await clearLegacyHttpCacheOnce(dir, clearFn), true)
  assert.equal(cleared, 1)
  assert.equal(await clearLegacyHttpCacheOnce(dir, clearFn), false)
  assert.equal(cleared, 1)
})

test('S19: removes incomplete .bin on metadata write failure and sweeps unpaired .bin on hydrate', () => {
  const dir = tmpDir()
  const cache = new SurgicalMediaCache(dir, { maxBytes: 1024, maxEntryBytes: 512 })

  const req = parseCacheableMediaRequest('/api/db/db1/thumbnail/hashFail?size=128', 'GET', {})!
  const hashDir = path.join(dir, 'db1', 'hashFail')
  fs.mkdirSync(hashDir, { recursive: true })
  // Create a directory at the exact metaPath so renameSync(tmpMeta, metaPath) fails AFTER binPath is renamed.
  const metaPath = path.join(hashDir, `${req.requestKey}.json`)
  fs.mkdirSync(metaPath)

  assert.equal(cache.put(req, { 'content-type': 'image/webp' }, Buffer.from('secret-bytes')), false)
  const binPath = path.join(hashDir, `${req.requestKey}.bin`)
  assert.ok(!fs.existsSync(binPath), 'incomplete .bin must be removed when metadata rename fails')
  fs.rmSync(metaPath, { recursive: true, force: true })

  // Simulate a crash leaving an unpaired .bin file on disk.
  const orphanHashDir = path.join(dir, 'db1', 'hashOrphan')
  fs.mkdirSync(orphanHashDir, { recursive: true })
  const orphanBin = path.join(orphanHashDir, 'deadbeef.bin')
  fs.writeFileSync(orphanBin, Buffer.from('crashed-bytes'))

  const hydrated = new SurgicalMediaCache(dir, { maxBytes: 1024, maxEntryBytes: 512 })
  assert.deepEqual(hydrated.listCachedHashes('db1'), [])
  assert.ok(!fs.existsSync(orphanBin), 'hydrate() must sweep unpaired .bin files')
  assert.ok(!fs.existsSync(orphanHashDir), 'hydrate() must prune emptied hash dir')
})

