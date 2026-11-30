/**
 * Temporary copies of remote media for native drag-out. The OS drop target
 * reads the file from disk, so a remote file has to land locally first.
 *
 * Copies are keyed by content so repeat drags reuse one file, and anything
 * not dragged for an hour is deleted. Without pruning, every drag left a
 * full-size copy behind in the OS temp directory forever.
 */

import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

export const DRAG_CACHE_MAX_AGE_MS = 60 * 60 * 1000
const ROOT_NAME = 'stimma-drag'
// Builds before this cache wrote one `stimma-drag-XXXXXX` mkdtemp directory
// per drag; sweep those up too.
const LEGACY_PREFIX = 'stimma-drag-'

export class DragCacheInvalidatedError extends Error {
  constructor() {
    super('Drag cache was invalidated during write')
    this.name = 'DragCacheInvalidatedError'
  }
}

let dragCacheGeneration = 0
let dragCacheOpChain: Promise<void> = Promise.resolve()

function enqueueDragOp<T>(fn: () => Promise<T>): Promise<T> {
  const run = dragCacheOpChain.then(fn, fn)
  dragCacheOpChain = run.then(
    () => undefined,
    () => undefined,
  )
  return run
}

export function getDragCacheGeneration(): number {
  return dragCacheGeneration
}

export async function cacheDragFile(
  tempDir: string,
  filename: string,
  data: Uint8Array,
  expectedGeneration?: number,
): Promise<string> {
  const name = path.basename(filename.replaceAll('\\', '/'))
  if (!name || name === '.' || name === '..') throw new Error('Invalid filename')
  const startGen = typeof expectedGeneration === 'number' ? expectedGeneration : dragCacheGeneration
  if (startGen !== dragCacheGeneration) {
    throw new DragCacheInvalidatedError()
  }
  // One directory per content+name preserves the filename the user sees on
  // drop and keeps two different files with the same name apart.
  const digest = crypto.createHash('sha256').update(name).update('\0').update(data).digest('hex').slice(0, 32)
  const directory = path.join(tempDir, ROOT_NAME, digest)
  const target = path.join(directory, name)

  return enqueueDragOp(async () => {
    if (dragCacheGeneration !== startGen) {
      throw new DragCacheInvalidatedError()
    }
    const now = new Date()
    try {
      await fs.promises.utimes(directory, now, now)
      await fs.promises.access(target)
      if (dragCacheGeneration !== startGen) {
        throw new DragCacheInvalidatedError()
      }
      return target
    } catch (error) {
      if (error instanceof DragCacheInvalidatedError) throw error
      // Not cached yet.
    }
    if (dragCacheGeneration !== startGen) {
      throw new DragCacheInvalidatedError()
    }
    await fs.promises.mkdir(directory, { recursive: true })
    if (dragCacheGeneration !== startGen) {
      await fs.promises.rm(directory, { recursive: true, force: true }).catch(() => {})
      throw new DragCacheInvalidatedError()
    }
    const partial = `${target}.${crypto.randomUUID()}.partial`
    try {
      await fs.promises.writeFile(partial, data)
      if (dragCacheGeneration !== startGen) {
        await fs.promises.rm(partial, { force: true }).catch(() => {})
        await fs.promises.rm(directory, { recursive: true, force: true }).catch(() => {})
        throw new DragCacheInvalidatedError()
      }
      await fs.promises.rename(partial, target)
    } catch (error) {
      await fs.promises.rm(partial, { force: true }).catch(() => {})
      throw error
    }
    return target
  })
}

export async function pruneDragCache(tempDir: string, now = Date.now()): Promise<void> {
  return enqueueDragOp(async () => {
    const cutoff = now - DRAG_CACHE_MAX_AGE_MS
    const stale = async (dir: string) => {
      try {
        return (await fs.promises.stat(dir)).mtimeMs < cutoff
      } catch {
        return false
      }
    }
    const root = path.join(tempDir, ROOT_NAME)
    const cached = await fs.promises.readdir(root).catch(() => [] as string[])
    const legacy = (await fs.promises.readdir(tempDir).catch(() => [] as string[]))
      .filter((entry) => entry.startsWith(LEGACY_PREFIX))
    for (const dir of [...cached.map((e) => path.join(root, e)), ...legacy.map((e) => path.join(tempDir, e))]) {
      if (await stale(dir)) await fs.promises.rm(dir, { recursive: true, force: true }).catch(() => {})
    }
  })
}

/**
 * Remove specific cached drag files (and their per-content parent directories)
 * if and only if they reside strictly inside `<tempDir>/stimma-drag/`.
 */
export async function evictDragCachePaths(tempDir: string, paths: Iterable<string>): Promise<number> {
  const pathList = [...paths]
  return enqueueDragOp(async () => {
    const root = path.resolve(tempDir, ROOT_NAME)
    const rootPrefix = root.endsWith(path.sep) ? root : `${root}${path.sep}`
    const targets = new Set<string>()

    for (const rawPath of pathList) {
      if (typeof rawPath !== 'string' || !rawPath) continue
      const resolved = path.resolve(rawPath)
      if (!resolved.startsWith(rootPrefix)) continue
      const relative = resolved.slice(rootPrefix.length)
      const firstSegment = relative.split(path.sep)[0]
      if (!firstSegment || firstSegment === '.' || firstSegment === '..') continue
      targets.add(path.join(root, firstSegment))
    }

    let removed = 0
    for (const dir of targets) {
      try {
        await fs.promises.access(dir)
        await fs.promises.rm(dir, { recursive: true, force: true })
        removed += 1
      } catch {
        // Already gone.
      }
    }
    return removed
  })
}

/**
 * Wipe `<tempDir>/stimma-drag/` and any legacy `stimma-drag-*` directories.
 * Called on permanent deletions, profile switches, and app quit so remote
 * full-size media never lingers in OS temp storage.
 */
export async function clearDragCache(
  tempDir: string,
  options?: { strict?: boolean },
): Promise<void> {
  const strict = options?.strict === true
  dragCacheGeneration += 1
  return enqueueDragOp(async () => {
    const root = path.join(tempDir, ROOT_NAME)
    if (strict) {
      await fs.promises.rm(root, { recursive: true, force: true })
    } else {
      await fs.promises.rm(root, { recursive: true, force: true }).catch(() => {})
    }
    let entries: string[]
    try {
      entries = await fs.promises.readdir(tempDir)
    } catch (error) {
      const code = (error as NodeJS.ErrnoException | null)?.code
      if (strict && code !== 'ENOENT') throw error
      entries = []
    }
    const legacy = entries.filter((entry) => entry.startsWith(LEGACY_PREFIX))
    for (const entry of legacy) {
      const target = path.join(tempDir, entry)
      if (strict) {
        await fs.promises.rm(target, { recursive: true, force: true })
      } else {
        await fs.promises.rm(target, { recursive: true, force: true }).catch(() => {})
      }
    }
  })
}

/** Synchronous variant for Electron's `will-quit` lifecycle hook. */
export function clearDragCacheSync(tempDir: string): void {
  dragCacheGeneration += 1
  const root = path.join(tempDir, ROOT_NAME)
  try {
    fs.rmSync(root, { recursive: true, force: true })
  } catch {
    // Best-effort on shutdown.
  }
  let entries: string[]
  try {
    entries = fs.readdirSync(tempDir)
  } catch {
    return
  }
  for (const entry of entries) {
    if (!entry.startsWith(LEGACY_PREFIX)) continue
    try {
      fs.rmSync(path.join(tempDir, entry), { recursive: true, force: true })
    } catch {
      // Best-effort on shutdown.
    }
  }
}

