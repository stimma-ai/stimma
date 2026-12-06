import assert from 'node:assert/strict'
import test from 'node:test'

import {
  CHECK_LIVE_CHUNK_SIZE,
  MEDIA_CACHE_NAME,
  clearBrowserMediaCache,
  createMediaCacheCoordinator,
  evictBrowserCacheHashes,
  getLastSeenDeletionEpoch,
  listBrowserCachedHashes,
  parseMediaCacheUrl,
  setLastSeenDeletionEpoch,
  shouldPrewarmDragSnapshot,
  type CacheLike,
  type CacheStorageLike,
  type StorageLike,
} from './mediaCache.ts'

function makeMemoryStorage(): StorageLike {
  const map = new Map<string, string>()
  return {
    getItem: (key) => map.get(key) ?? null,
    setItem: (key, value) => {
      map.set(key, value)
    },
  }
}

function makeFakeCacheStorage(initialUrls: string[] = []): {
  storage: CacheStorageLike
  urls: Set<string>
} {
  const urls = new Set<string>(initialUrls)
  const cache: CacheLike = {
    async keys() {
      return [...urls].map((url) => ({ url }))
    },
    async delete(request) {
      const url = typeof request === 'string' ? request : request.url
      return urls.delete(url)
    },
  }
  return {
    urls,
    storage: {
      async open(name) {
        assert.equal(name, MEDIA_CACHE_NAME)
        return cache
      },
      async delete(name) {
        if (name === MEDIA_CACHE_NAME) {
          urls.clear()
          return true
        }
        return false
      },
    },
  }
}

test('parseMediaCacheUrl extracts (dbGuid, fileHash) from hash-keyed media routes only', () => {
  assert.deepEqual(
    parseMediaCacheUrl('http://127.0.0.1:9191/api/db/db_abc/thumbnail/hash123?size=256&v=14'),
    { dbGuid: 'db_abc', fileHash: 'hash123' },
  )
  assert.deepEqual(
    parseMediaCacheUrl('/api/db/db_abc/media/by-hash/hash456/variant/screen?v=1'),
    { dbGuid: 'db_abc', fileHash: 'hash456' },
  )
  assert.deepEqual(
    parseMediaCacheUrl('/api/db/db_abc/media/by-hash/hash789/playback/master.m3u8'),
    { dbGuid: 'db_abc', fileHash: 'hash789' },
  )
  assert.deepEqual(
    parseMediaCacheUrl('/api/db/db_abc/media/by-hash/hash000/mse-loop/segment'),
    { dbGuid: 'db_abc', fileHash: 'hash000' },
  )
  assert.equal(parseMediaCacheUrl('/api/db/db_abc/media/42/thumbnail'), null)
  assert.equal(parseMediaCacheUrl('/api/settings'), null)
})

test('shouldPrewarmDragSnapshot disables eager remote dragCache prewarming on slide view', () => {
  assert.equal(shouldPrewarmDragSnapshot(true, false), true)
  assert.equal(shouldPrewarmDragSnapshot(true, true), false)
  assert.equal(shouldPrewarmDragSnapshot(false, false), false)
  assert.equal(shouldPrewarmDragSnapshot(false, true), false)
})

test('browser Cache Storage helpers list, surgically evict, and clear by dbGuid', async () => {
  const { storage, urls } = makeFakeCacheStorage([
    'https://app.example/api/db/db1/thumbnail/h1?size=128',
    'https://app.example/api/db/db1/media/by-hash/h1/variant/screen',
    'https://app.example/api/db/db1/thumbnail/h2?size=128',
    'https://app.example/api/db/db2/thumbnail/h1?size=128',
  ])

  assert.deepEqual((await listBrowserCachedHashes('db1', storage)).sort(), ['h1', 'h2'])
  assert.deepEqual(await listBrowserCachedHashes('db2', storage), ['h1'])

  const evicted = await evictBrowserCacheHashes('db1', ['h1'], storage)
  assert.equal(evicted, 2)
  assert.deepEqual(await listBrowserCachedHashes('db1', storage), ['h2'])
  assert.deepEqual(await listBrowserCachedHashes('db2', storage), ['h1'])

  await clearBrowserMediaCache('db1', storage)
  assert.deepEqual(await listBrowserCachedHashes('db1', storage), [])
  assert.equal(urls.size, 1)
})

test('online permanent deletion evicts desktop + browser caches, clears dragCache, and advances epoch', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 4, local)

  const desktopEvicted: Array<{ dbGuid: string; hashes: string[] }> = []
  let dragCleared = 0
  const { storage: browserCache, urls } = makeFakeCacheStorage([
    'https://app.example/api/db/db1/thumbnail/victim1?size=256',
    'https://app.example/api/db/db1/thumbnail/survivor1?size=256',
  ])

  let fetchCalls = 0
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => ['survivor1'],
    evictDesktopHashes: async (dbGuid, hashes) => {
      desktopEvicted.push({ dbGuid, hashes })
      return hashes.length
    },
    clearDesktopDragCache: async () => {
      dragCleared += 1
    },
    storage: () => local,
    cacheStorage: () => browserCache,
    fetchImpl: (async () => {
      fetchCalls += 1
      throw new Error('Unexpected check-live fetch during sequential online delete')
    }) as unknown as typeof fetch,
  })

  await coordinator.handlePermanentDeletionEvent({
    db_guid: 'db1',
    file_hash: 'victim1',
    file_hashes: ['victim1'],
    media_ids: [101],
    deletion_epoch: 5,
  })

  assert.deepEqual(desktopEvicted, [{ dbGuid: 'db1', hashes: ['victim1'] }])
  assert.equal(dragCleared, 1)
  assert.equal(urls.size, 1)
  assert.ok(urls.has('https://app.example/api/db/db1/thumbnail/survivor1?size=256'))
  assert.equal(getLastSeenDeletionEpoch('db1', local), 5)
  assert.equal(fetchCalls, 0)
})

test('offline reconnect sends zero requests when deletion_epoch matches', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 7, local)

  let fetchCalls = 0
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => ['h1', 'h2'],
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {},
    storage: () => local,
    cacheStorage: () => null,
    fetchImpl: (async () => {
      fetchCalls += 1
      throw new Error('Should not call check-live when epochs match')
    }) as unknown as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 7)
  assert.deepEqual(result, { checked: 0, evicted: 0, requests: 0 })
  assert.equal(fetchCalls, 0)
})

test('offline reconnect chunks cached hashes into 1,000-item check-live batches and evicts dead hashes', async () => {
  assert.equal(CHECK_LIVE_CHUNK_SIZE, 1000)

  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 2, local)

  // 2,350 total unique hashes across desktop + browser caches (1,500 desktop + 850 browser-only).
  const desktopHashes = Array.from({ length: 1500 }, (_, i) => `hash_${i}`)
  const browserOnlyHashes = Array.from({ length: 850 }, (_, i) => `hash_${1500 + i}`)
  const allHashes = [...desktopHashes, ...browserOnlyHashes]
  const liveHashes = new Set(allHashes.filter((_, idx) => idx % 2 === 0))

  const { storage: browserCache, urls } = makeFakeCacheStorage(
    browserOnlyHashes.map((h) => `https://app.example/api/db/db1/thumbnail/${h}?size=128`),
  )

  const desktopEvicted: string[] = []
  let dragCleared = 0
  const chunkSizes: number[] = []
  const seenHeaders: Array<Record<string, string>> = []

  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => '4321',
    listDesktopHashes: async () => desktopHashes,
    evictDesktopHashes: async (_dbGuid, hashes) => {
      desktopEvicted.push(...hashes)
      return hashes.length
    },
    clearDesktopDragCache: async () => {
      dragCleared += 1
    },
    storage: () => local,
    cacheStorage: () => browserCache,
    fetchImpl: (async (url, init) => {
      assert.equal(url, 'http://127.0.0.1:9191/api/db/db1/cache/check-live')
      assert.equal(init?.method, 'POST')
      seenHeaders.push((init?.headers ?? {}) as Record<string, string>)
      const body = JSON.parse(String(init?.body)) as { hashes: string[] }
      chunkSizes.push(body.hashes.length)
      const live = body.hashes.filter((h) => liveHashes.has(h))
      return new Response(JSON.stringify({ live, deletion_epoch: 9 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }) as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 9)
  assert.deepEqual(chunkSizes, [1000, 1000, 350])
  assert.equal(result.requests, 3)
  assert.equal(result.checked, 2350)
  assert.equal(result.evicted, 1175)
  assert.equal(desktopEvicted.length, 1175)
  assert.equal(dragCleared, 1)
  assert.equal(getLastSeenDeletionEpoch('db1', local), 9)
  assert.equal(seenHeaders[0]['X-Profile-ID'], 'profile-1')
  assert.equal(seenHeaders[0]['X-Profile-PIN'], '4321')

  // Browser Cache Storage keeps only the surviving even-indexed browser hashes (425 of 850).
  assert.equal(urls.size, 425)
  for (const url of urls) {
    const parsed = parseMediaCacheUrl(url)!
    assert.ok(liveHashes.has(parsed.fileHash))
  }
})

test('failed check-live leaves last_seen_deletion_epoch unchanged so reconnect retries', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 1, local)

  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => ['h1'],
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {},
    storage: () => local,
    cacheStorage: () => null,
    fetchImpl: (async () => new Response(JSON.stringify({ detail: 'PIN required' }), { status: 403 })) as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 3)
  assert.equal(result.evicted, 0)
  assert.equal(result.requests, 1)
  assert.equal(getLastSeenDeletionEpoch('db1', local), 1)
})

test('S4: retries multi-chunk reconciliation when deletion_epoch shifts mid-pass instead of saving stale epoch', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 2, local)

  const cached = new Set(['h1', 'h2', 'h3', 'h4'])
  const live = new Set(['h1', 'h2', 'h3', 'h4'])
  let serverEpoch = 5
  let callNum = 0

  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => [...cached],
    evictDesktopHashes: async (_dbGuid, hashes) => {
      let n = 0
      for (const h of hashes) if (cached.delete(h)) n += 1
      return n
    },
    clearDesktopDragCache: async () => {},
    storage: () => local,
    cacheStorage: () => null,
    chunkSize: 2,
    fetchImpl: (async (_url, init) => {
      callNum += 1
      const body = JSON.parse(String(init?.body)) as { hashes: string[] }
      // Between chunk 1 and chunk 2 of pass 1, h1 (already checked in chunk 1!) is permanently deleted.
      if (callNum === 2) {
        live.delete('h1')
        serverEpoch = 6
      }
      const chunkLive = body.hashes.filter((h) => live.has(h))
      return new Response(JSON.stringify({ live: chunkLive, deletion_epoch: serverEpoch }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }) as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 5)
  // Pass 1 checked 2 chunks (epochs 5 and 6 -> mismatch), Pass 2 re-checked both chunks at epoch 6 and evicted h1!
  assert.equal(result.requests, 4)
  assert.equal(result.evicted, 1)
  assert.ok(!cached.has('h1'))
  assert.equal(getLastSeenDeletionEpoch('db1', local), 6)
})

test('S6: reconnect with changed deletion_epoch clears desktop dragCache even when surgical cache is empty', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 2, local)

  let dragCleared = 0
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => [],
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {
      dragCleared += 1
    },
    storage: () => local,
    cacheStorage: () => null,
    fetchImpl: (async () => {
      throw new Error('No check-live request expected when surgical cache is empty')
    }) as unknown as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 5)
  assert.deepEqual(result, { checked: 0, evicted: 0, requests: 0 })
  assert.equal(dragCleared, 1)
  assert.equal(getLastSeenDeletionEpoch('db1', local), 5)
})

test('S1: profiles_updated with has_pin=true syncs desktop + browser caches and clears dragCache', async () => {
  const local = makeMemoryStorage()
  const { storage: browserCache, urls } = makeFakeCacheStorage([
    'https://app.example/api/db/db1/thumbnail/secret1?size=128',
    'https://app.example/api/db/db2/thumbnail/other1?size=128',
  ])
  const syncedDesktop: Array<Array<{ dbGuid: string; hasPin: boolean }>> = []
  let dragCleared = 0

  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => [],
    evictDesktopHashes: async () => 0,
    syncDesktopProfileStates: async (states) => {
      syncedDesktop.push(states)
    },
    clearDesktopDragCache: async () => {
      dragCleared += 1
    },
    storage: () => local,
    cacheStorage: () => browserCache,
    fetchImpl: (async () => {
      throw new Error('Unexpected fetch')
    }) as unknown as typeof fetch,
  })

  await coordinator.handleProfileUpdatedEvent({ db_guid: 'db1', has_pin: true })
  assert.deepEqual(syncedDesktop, [[{ dbGuid: 'db1', hasPin: true }]])
  assert.equal(dragCleared, 1)
  assert.equal(urls.size, 1)
  assert.ok(urls.has('https://app.example/api/db/db2/thumbnail/other1?size=128'))
})

test('S14: reconcileDeletionEpoch invalidates pending writes BEFORE taking cache inventory even when empty', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 2, local)

  const order: string[] = []
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => true,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    invalidateDesktopWrites: async (dbGuid) => {
      order.push(`invalidate:${dbGuid}`)
    },
    listDesktopHashes: async (dbGuid) => {
      order.push(`list:${dbGuid}`)
      return []
    },
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {
      order.push('clearDrag')
    },
    storage: () => local,
    cacheStorage: () => null,
    fetchImpl: (async () => {
      throw new Error('Unexpected fetch')
    }) as unknown as typeof fetch,
  })

  await coordinator.reconcileDeletionEpoch('db1', 5)
  assert.deepEqual(order, ['clearDrag', 'invalidate:db1', 'list:db1'])
  assert.equal(getLastSeenDeletionEpoch('db1', local), 5)

  // Subsequent reconcile at same epoch is a no-op.
  order.length = 0
  await coordinator.reconcileDeletionEpoch('db1', 5)
  assert.deepEqual(order, [])
})

test('S14: timed-out SW pending-write barrier prevents advancing last_seen_deletion_epoch', async () => {
  const local = makeMemoryStorage()
  setLastSeenDeletionEpoch('db1', 2, local)

  let cacheOpenCalls = 0
  const baseStorage = makeFakeCacheStorage([]).storage
  const trackedStorage: CacheStorageLike = {
    async open(name) {
      cacheOpenCalls += 1
      return baseStorage.open(name)
    },
    delete: (name) => baseStorage.delete(name),
  }
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => false,
    getApiBase: () => 'https://app.example/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => [],
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {},
    storage: () => local,
    cacheStorage: () => trackedStorage,
    // Simulate a timed-out SW message (returns null while cache.put() is still streaming).
    sendSwMessage: async () => null,
    fetchImpl: (async () => {
      throw new Error('Unexpected fetch')
    }) as unknown as typeof fetch,
  })

  const result = await coordinator.reconcileDeletionEpoch('db1', 5)
  assert.deepEqual(result, { checked: 0, evicted: 0, requests: 0 })
  assert.equal(cacheOpenCalls, 0)
  // Epoch MUST remain 2 so the next reconnect retries reconciliation once writes drain.
  assert.equal(getLastSeenDeletionEpoch('db1', local), 2)
})



test('a permanent deletion and a cache reset also drop decoded images held in memory', async () => {
  const evicted: string[][] = []
  let cleared = 0
  const coordinator = createMediaCacheCoordinator({
    isDesktop: () => false,
    getApiBase: () => 'http://127.0.0.1:9191/api',
    getCurrentDbGuid: () => 'db1',
    getCurrentProfileId: () => 'profile-1',
    getCachedPin: () => null,
    listDesktopHashes: async () => [],
    evictDesktopHashes: async () => 0,
    clearDesktopDragCache: async () => {},
    evictMemoryHashes: (hashes) => { evicted.push(hashes) },
    clearMemoryCache: () => { cleared += 1 },
    storage: () => makeMemoryStorage(),
    cacheStorage: () => null,
    fetchImpl: (async () => { throw new Error('no network') }) as unknown as typeof fetch,
  })

  await coordinator.handlePermanentDeletionEvent({ db_guid: 'db1', file_hashes: ['gone1', 'gone2'] })
  assert.deepEqual(evicted, [['gone1', 'gone2']])
  await coordinator.clearAllCaches('db1')
  assert.equal(cleared, 1)
})
