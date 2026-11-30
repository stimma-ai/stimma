/**
 * Surgical, file_hash-keyed disk cache for Electron's local proxy.
 *
 * Backend media endpoints serve `Cache-Control: no-store` so Chromium's
 * opaque HTTP disk cache never retains deleted media bytes. To keep LAN,
 * WAN, and cellular browsing fast without sacrificing permanent deletion,
 * the proxy caches eligible hash-keyed media responses here — organized on
 * disk as `<cacheDir>/<dbGuid>/<fileHash>/<requestKey>.{bin,json}`.
 *
 * Because every cached byte lives under its `(dbGuid, fileHash)` directory:
 * - Online permanent deletions immediately remove `<dbGuid>/<fileHash>`
 *   and every thumbnail/variant/segment cached for that hash.
 * - Offline reconnect reconciliation lists cached hashes for a `dbGuid`,
 *   checks them against `POST /api/db/{db_guid}/cache/check-live`, and
 *   surgically evicts any hash the server no longer considers live.
 * - Requests carrying profile PIN credentials bypass this cache entirely
 *   so locked profiles always validate PINs on the backend.
 */

import crypto from 'node:crypto'
import fs from 'node:fs'
import type http from 'node:http'
import path from 'node:path'

export const MEDIA_CACHE_MAX_BYTES = 256 * 1024 * 1024 // 256 MiB
export const MEDIA_CACHE_MAX_ENTRY_BYTES = 16 * 1024 * 1024 // 16 MiB

const SAFE_SEGMENT_RE = /^[a-zA-Z0-9_-]{1,128}$/
const THUMB_PATH_RE = /^\/api\/db\/([^/]+)\/thumbnail\/([^/]+)$/
const BY_HASH_PATH_RE =
  /^\/api\/db\/([^/]+)\/media\/by-hash\/([^/]+)\/(?:variant\/[^/]+|file|playback(?:\/.*)?|mse-loop(?:\/.*)?)$/

const CACHED_HEADER_NAMES = [
  'content-type',
  'content-encoding',
  'vary',
  'accept-ranges',
  'etag',
  'last-modified',
] as const

export interface ParsedMediaCacheKey {
  dbGuid: string
  fileHash: string
  requestKey: string
  acceptsGzip: boolean
}

export interface CachedMediaResponse {
  statusCode: number
  headers: Record<string, string>
  body: Buffer
}

interface CacheMeta {
  dbGuid: string
  fileHash: string
  requestKey: string
  headers: Record<string, string>
  size: number
  lastUsedAt: number
}

interface CacheEntry extends CacheMeta {
  entryId: string
  binPath: string
  metaPath: string
}

export function isSafeCacheSegment(value: string): boolean {
  return SAFE_SEGMENT_RE.test(value)
}

/**
 * Detect whether a request carries profile PIN credentials in headers or URL.
 * PIN-protected media must always reach the backend for PIN authorization.
 */
export function requestHasPinCredential(
  rawUrl: string | undefined,
  headers: http.IncomingHttpHeaders,
): boolean {
  if (headers['x-profile-pin']) return true
  if (!rawUrl) return false
  return /(?:[?&]pin=|\/pin\/)/i.test(rawUrl)
}

/**
 * Parse a proxy request into a surgical media cache key, or return null if
 * the request is not eligible for hash-keyed caching.
 */
export function parseCacheableMediaRequest(
  rawUrl: string | undefined,
  method: string | undefined,
  headers: http.IncomingHttpHeaders,
): ParsedMediaCacheKey | null {
  if (method !== 'GET' || !rawUrl) return null
  if (headers.range) return null
  if (requestHasPinCredential(rawUrl, headers)) return null

  let parsed: URL
  try {
    parsed = new URL(rawUrl, 'http://127.0.0.1')
  } catch {
    return null
  }

  const match = THUMB_PATH_RE.exec(parsed.pathname) ?? BY_HASH_PATH_RE.exec(parsed.pathname)
  if (!match) return null

  let dbGuid: string
  let fileHash: string
  try {
    dbGuid = decodeURIComponent(match[1])
    fileHash = decodeURIComponent(match[2])
  } catch {
    return null
  }
  if (!isSafeCacheSegment(dbGuid) || !isSafeCacheSegment(fileHash)) return null

  // Sort query params for a stable key regardless of param ordering.
  const sortedParams = [...parsed.searchParams.entries()].sort(([aK, aV], [bK, bV]) =>
    aK === bK ? aV.localeCompare(bV) : aK.localeCompare(bK),
  )
  const canonicalQuery = sortedParams.map(([k, v]) => `${k}=${v}`).join('&')
  const acceptsGzip = /\bgzip\b/i.test(String(headers['accept-encoding'] ?? ''))
  const encodingBucket = acceptsGzip ? 'gzip' : 'identity'

  const requestKey = crypto
    .createHash('sha256')
    .update(`${parsed.pathname}?${canonicalQuery}\0${encodingBucket}`)
    .digest('hex')
    .slice(0, 32)

  return { dbGuid, fileHash, requestKey, acceptsGzip }
}

export interface CacheWriteToken {
  dbGuid: string
  fileHash: string
  globalGen: number
  dbGen: number
  hashGen: number
}

export class SurgicalMediaCache {
  readonly cacheDir: string
  readonly maxBytes: number
  readonly maxEntryBytes: number

  // Insertion-ordered map: oldest (LRU) at head, newest (MRU) at tail.
  private readonly entries = new Map<string, CacheEntry>()
  // dbGuid -> fileHash -> Set<entryId>
  private readonly byDbAndHash = new Map<string, Map<string, Set<string>>>()
  private totalBytes = 0

  // Monotonic invalidation generations so an in-flight upstream fetch that
  // started before an eviction/clear can never write deleted bytes back to disk.
  private globalGen = 0
  private readonly dbGens = new Map<string, number>()
  private readonly hashGens = new Map<string, number>()

  constructor(
    cacheDir: string,
    options?: { maxBytes?: number; maxEntryBytes?: number },
  ) {
    this.cacheDir = cacheDir
    this.maxBytes = options?.maxBytes ?? MEDIA_CACHE_MAX_BYTES
    this.maxEntryBytes = options?.maxEntryBytes ?? MEDIA_CACHE_MAX_ENTRY_BYTES
    this.hydrateFromDisk()
  }

  private hashGenKey(dbGuid: string, fileHash: string): string {
    return `${dbGuid}\0${fileHash}`
  }

  beginWrite(key: ParsedMediaCacheKey): CacheWriteToken {
    return {
      dbGuid: key.dbGuid,
      fileHash: key.fileHash,
      globalGen: this.globalGen,
      dbGen: this.dbGens.get(key.dbGuid) ?? 0,
      hashGen: this.hashGens.get(this.hashGenKey(key.dbGuid, key.fileHash)) ?? 0,
    }
  }

  isWriteTokenCurrent(token: CacheWriteToken): boolean {
    if (token.globalGen !== this.globalGen) return false
    if (token.dbGen !== (this.dbGens.get(token.dbGuid) ?? 0)) return false
    if (token.hashGen !== (this.hashGens.get(this.hashGenKey(token.dbGuid, token.fileHash)) ?? 0)) {
      return false
    }
    return true
  }

  private entryIdFor(dbGuid: string, fileHash: string, requestKey: string): string {
    return `${dbGuid}/${fileHash}/${requestKey}`
  }

  private hashDir(dbGuid: string, fileHash: string): string {
    return path.join(this.cacheDir, dbGuid, fileHash)
  }

  private indexEntry(entry: CacheEntry): void {
    const existing = this.entries.get(entry.entryId)
    if (existing) {
      this.totalBytes -= existing.size
      this.entries.delete(entry.entryId)
    }
    this.entries.set(entry.entryId, entry)
    this.totalBytes += entry.size

    let dbMap = this.byDbAndHash.get(entry.dbGuid)
    if (!dbMap) {
      dbMap = new Map()
      this.byDbAndHash.set(entry.dbGuid, dbMap)
    }
    let hashSet = dbMap.get(entry.fileHash)
    if (!hashSet) {
      hashSet = new Set()
      dbMap.set(entry.fileHash, hashSet)
    }
    hashSet.add(entry.entryId)
  }

  private unindexEntry(entry: CacheEntry): void {
    if (this.entries.delete(entry.entryId)) {
      this.totalBytes = Math.max(0, this.totalBytes - entry.size)
    }
    const dbMap = this.byDbAndHash.get(entry.dbGuid)
    if (!dbMap) return
    const hashSet = dbMap.get(entry.fileHash)
    if (hashSet) {
      hashSet.delete(entry.entryId)
      if (hashSet.size === 0) dbMap.delete(entry.fileHash)
    }
    if (dbMap.size === 0) this.byDbAndHash.delete(entry.dbGuid)
  }

  private removeEmptyParentDirs(dbGuid: string, fileHash: string): void {
    const hDir = this.hashDir(dbGuid, fileHash)
    try {
      if (fs.readdirSync(hDir).length === 0) fs.rmdirSync(hDir)
    } catch {
      // Already gone or non-empty.
    }
    const dDir = path.join(this.cacheDir, dbGuid)
    try {
      if (fs.readdirSync(dDir).length === 0) fs.rmdirSync(dDir)
    } catch {
      // Already gone or non-empty.
    }
  }

  private hydrateFromDisk(): void {
    if (!fs.existsSync(this.cacheDir)) return
    const loaded: CacheEntry[] = []

    let dbDirs: fs.Dirent[]
    try {
      dbDirs = fs.readdirSync(this.cacheDir, { withFileTypes: true })
    } catch {
      return
    }

    for (const dbDirent of dbDirs) {
      if (!dbDirent.isDirectory() || !isSafeCacheSegment(dbDirent.name)) continue
      const dbGuid = dbDirent.name
      const dbPath = path.join(this.cacheDir, dbGuid)

      let hashDirs: fs.Dirent[]
      try {
        hashDirs = fs.readdirSync(dbPath, { withFileTypes: true })
      } catch {
        continue
      }

      for (const hashDirent of hashDirs) {
        if (!hashDirent.isDirectory() || !isSafeCacheSegment(hashDirent.name)) continue
        const fileHash = hashDirent.name
        const hashPath = path.join(dbPath, fileHash)

        let files: string[]
        try {
          files = fs.readdirSync(hashPath)
        } catch {
          continue
        }

        const validRequestKeys = new Set<string>()
        for (const file of files) {
          if (file.endsWith('.tmp')) {
            try {
              fs.rmSync(path.join(hashPath, file), { force: true })
            } catch {
              // Best-effort cleanup of interrupted write.
            }
            continue
          }
          if (!file.endsWith('.json')) continue
          const requestKey = file.slice(0, -'.json'.length)
          if (!isSafeCacheSegment(requestKey)) continue
          const metaPath = path.join(hashPath, file)
          const binPath = path.join(hashPath, `${requestKey}.bin`)
          try {
            const rawMeta = JSON.parse(fs.readFileSync(metaPath, 'utf8')) as Partial<CacheMeta>
            const stat = fs.statSync(binPath)
            if (
              !stat.isFile() ||
              rawMeta.dbGuid !== dbGuid ||
              rawMeta.fileHash !== fileHash ||
              rawMeta.requestKey !== requestKey ||
              typeof rawMeta.headers !== 'object' ||
              rawMeta.headers === null
            ) {
              fs.rmSync(metaPath, { force: true })
              fs.rmSync(binPath, { force: true })
              continue
            }
            validRequestKeys.add(requestKey)
            loaded.push({
              entryId: this.entryIdFor(dbGuid, fileHash, requestKey),
              dbGuid,
              fileHash,
              requestKey,
              headers: rawMeta.headers as Record<string, string>,
              size: stat.size,
              lastUsedAt: typeof rawMeta.lastUsedAt === 'number' ? rawMeta.lastUsedAt : stat.mtimeMs,
              binPath,
              metaPath,
            })
          } catch {
            try {
              fs.rmSync(metaPath, { force: true })
              fs.rmSync(binPath, { force: true })
            } catch {
              // Ignore cleanup errors.
            }
          }
        }

        // Sweep unpaired .bin files left behind by a crash or failed metadata write.
        for (const file of files) {
          if (!file.endsWith('.bin')) continue
          const requestKey = file.slice(0, -'.bin'.length)
          if (!validRequestKeys.has(requestKey)) {
            try {
              fs.rmSync(path.join(hashPath, file), { force: true })
            } catch {
              // Best-effort cleanup.
            }
          }
        }

        try {
          if (fs.readdirSync(hashPath).length === 0) fs.rmdirSync(hashPath)
        } catch {
          // Non-empty or already removed.
        }
      }

      try {
        if (fs.readdirSync(dbPath).length === 0) fs.rmdirSync(dbPath)
      } catch {
        // Non-empty or already removed.
      }
    }

    // Order oldest -> newest so Map iteration order is LRU -> MRU.
    loaded.sort((a, b) => a.lastUsedAt - b.lastUsedAt)
    for (const entry of loaded) {
      this.indexEntry(entry)
    }
    this.enforceMaxBytes()
  }

  private enforceMaxBytes(): void {
    while (this.totalBytes > this.maxBytes && this.entries.size > 0) {
      const oldest = this.entries.values().next().value as CacheEntry | undefined
      if (!oldest) break
      this.unindexEntry(oldest)
      try {
        fs.rmSync(oldest.binPath, { force: true })
        fs.rmSync(oldest.metaPath, { force: true })
      } catch {
        // Ignore removal errors.
      }
      this.removeEmptyParentDirs(oldest.dbGuid, oldest.fileHash)
    }
  }

  get(key: ParsedMediaCacheKey): CachedMediaResponse | null {
    const entryId = this.entryIdFor(key.dbGuid, key.fileHash, key.requestKey)
    const entry = this.entries.get(entryId)
    if (!entry) return null

    let body: Buffer
    try {
      body = fs.readFileSync(entry.binPath)
    } catch {
      this.unindexEntry(entry)
      try {
        fs.rmSync(entry.metaPath, { force: true })
      } catch {
        // Ignore.
      }
      this.removeEmptyParentDirs(entry.dbGuid, entry.fileHash)
      return null
    }

    // Touch LRU position.
    entry.lastUsedAt = Date.now()
    this.entries.delete(entryId)
    this.entries.set(entryId, entry)

    return {
      statusCode: 200,
      headers: {
        ...entry.headers,
        'content-length': String(body.length),
        'cache-control': 'no-store',
      },
      body,
    }
  }

  put(
    key: ParsedMediaCacheKey,
    upstreamHeaders: http.IncomingHttpHeaders,
    body: Buffer,
    token?: CacheWriteToken,
  ): boolean {
    if (token && !this.isWriteTokenCurrent(token)) {
      return false
    }
    if (body.length === 0 || body.length > this.maxEntryBytes || body.length > this.maxBytes) {
      return false
    }

    const rawEncoding = upstreamHeaders['content-encoding']
    const contentEncoding = Array.isArray(rawEncoding)
      ? rawEncoding[0]?.toLowerCase()
      : rawEncoding?.toLowerCase()
    if (contentEncoding && contentEncoding !== 'identity') {
      if (!(contentEncoding === 'gzip' && key.acceptsGzip)) return false
    }

    const storedHeaders: Record<string, string> = {}
    for (const name of CACHED_HEADER_NAMES) {
      const val = upstreamHeaders[name]
      if (typeof val === 'string' && val.length > 0) {
        storedHeaders[name] = val
      } else if (Array.isArray(val) && val.length > 0) {
        storedHeaders[name] = val.join(', ')
      }
    }
    storedHeaders['cache-control'] = 'no-store'
    storedHeaders['content-length'] = String(body.length)

    const dir = this.hashDir(key.dbGuid, key.fileHash)
    const binPath = path.join(dir, `${key.requestKey}.bin`)
    const metaPath = path.join(dir, `${key.requestKey}.json`)
    const nonce = crypto.randomUUID()
    const tmpBin = `${binPath}.${nonce}.tmp`
    const tmpMeta = `${metaPath}.${nonce}.tmp`
    const now = Date.now()
    const meta: CacheMeta = {
      dbGuid: key.dbGuid,
      fileHash: key.fileHash,
      requestKey: key.requestKey,
      headers: storedHeaders,
      size: body.length,
      lastUsedAt: now,
    }

    try {
      fs.mkdirSync(dir, { recursive: true })
      fs.writeFileSync(tmpBin, body)
      fs.writeFileSync(tmpMeta, JSON.stringify(meta))
      fs.renameSync(tmpBin, binPath)
      fs.renameSync(tmpMeta, metaPath)
    } catch {
      for (const p of [tmpBin, tmpMeta, binPath, metaPath]) {
        try {
          fs.rmSync(p, { force: true })
        } catch {
          // Ignore cleanup errors.
        }
      }
      const existing = this.entries.get(this.entryIdFor(key.dbGuid, key.fileHash, key.requestKey))
      if (existing) this.unindexEntry(existing)
      try {
        if (fs.existsSync(dir) && fs.readdirSync(dir).length === 0) {
          fs.rmdirSync(dir)
        }
      } catch {
        // Ignore.
      }
      return false
    }

    const entry: CacheEntry = {
      ...meta,
      entryId: this.entryIdFor(key.dbGuid, key.fileHash, key.requestKey),
      binPath,
      metaPath,
    }
    this.indexEntry(entry)
    this.enforceMaxBytes()
    return true
  }

  /**
   * Invalidate all in-flight upstream cache fills for `dbGuid` without
   * deleting already-cached entries. Called before taking cache inventory on a
   * deletion-epoch advance so an already-downloading response from before the
   * delete cannot commit after reconciliation records the new epoch.
   */
  invalidatePendingWrites(dbGuid: string): void {
    if (!isSafeCacheSegment(dbGuid)) return
    this.dbGens.set(dbGuid, (this.dbGens.get(dbGuid) ?? 0) + 1)
  }

  /**
   * Surgically delete every cached response for the given `file_hash`es under `dbGuid`.
   * Returns the number of hashes actually removed.
   */
  evictHashes(dbGuid: string, hashes: Iterable<string>): number {
    if (!isSafeCacheSegment(dbGuid)) return 0
    const dbMap = this.byDbAndHash.get(dbGuid)
    const uniqueHashes = new Set<string>()
    for (const hash of hashes) {
      if (typeof hash === 'string' && isSafeCacheSegment(hash)) {
        uniqueHashes.add(hash)
      }
    }
    if (uniqueHashes.size === 0) return 0

    let evictedCount = 0
    for (const fileHash of uniqueHashes) {
      // Invalidate any in-flight upstream fetch for this (dbGuid, fileHash).
      const gKey = this.hashGenKey(dbGuid, fileHash)
      this.hashGens.set(gKey, (this.hashGens.get(gKey) ?? 0) + 1)

      let existed = false
      const entryIds = dbMap?.get(fileHash)
      if (entryIds) {
        existed = true
        for (const entryId of [...entryIds]) {
          const entry = this.entries.get(entryId)
          if (entry) this.unindexEntry(entry)
        }
      }
      const dir = this.hashDir(dbGuid, fileHash)
      if (fs.existsSync(dir)) {
        existed = true
        try {
          fs.rmSync(dir, { recursive: true, force: true })
        } catch {
          // Best-effort removal.
        }
      }
      if (existed) evictedCount += 1
    }

    const dbDir = path.join(this.cacheDir, dbGuid)
    try {
      if (fs.existsSync(dbDir) && fs.readdirSync(dbDir).length === 0) {
        fs.rmdirSync(dbDir)
      }
    } catch {
      // Ignore.
    }

    return evictedCount
  }

  /** Return all locally cached `file_hash` values for `dbGuid`. */
  listCachedHashes(dbGuid: string): string[] {
    if (!isSafeCacheSegment(dbGuid)) return []
    const dbMap = this.byDbAndHash.get(dbGuid)
    if (!dbMap) return []
    return [...dbMap.keys()]
  }

  /** Clear cached media for a single `dbGuid`, or across all profiles when omitted. */
  clear(dbGuid?: string): void {
    if (dbGuid !== undefined) {
      if (!isSafeCacheSegment(dbGuid)) return
      this.dbGens.set(dbGuid, (this.dbGens.get(dbGuid) ?? 0) + 1)
      const dbMap = this.byDbAndHash.get(dbGuid)
      if (dbMap) {
        for (const entryIds of [...dbMap.values()]) {
          for (const entryId of [...entryIds]) {
            const entry = this.entries.get(entryId)
            if (entry) this.unindexEntry(entry)
          }
        }
      }
      try {
        fs.rmSync(path.join(this.cacheDir, dbGuid), { recursive: true, force: true })
      } catch {
        // Ignore.
      }
      return
    }

    this.globalGen += 1
    this.entries.clear()
    this.byDbAndHash.clear()
    this.totalBytes = 0
    try {
      fs.rmSync(this.cacheDir, { recursive: true, force: true })
    } catch {
      // Ignore.
    }
  }

  get byteSize(): number {
    return this.totalBytes
  }

  get entryCount(): number {
    return this.entries.size
  }
}

const LEGACY_HTTP_CACHE_SENTINEL = '.http-cache-cleared-v2'

/**
 * One-time upgrade cleanup: prior releases served media with 1-year `immutable`
 * HTTP cache headers on the same Chromium profile and local proxy port. Clear
 * Chromium's opaque HTTP cache before rendering any window so stale entries
 * cannot bypass PIN checks or serve permanently deleted media.
 */
export async function clearLegacyHttpCacheOnce(
  dataDir: string,
  clearCacheFn: () => Promise<void>,
): Promise<boolean> {
  const markerPath = path.join(dataDir, LEGACY_HTTP_CACHE_SENTINEL)
  if (fs.existsSync(markerPath)) return false
  await clearCacheFn()
  fs.mkdirSync(dataDir, { recursive: true })
  const tmpPath = `${markerPath}.${crypto.randomUUID()}.tmp`
  fs.writeFileSync(tmpPath, '1\n')
  fs.renameSync(tmpPath, markerPath)
  return true
}
