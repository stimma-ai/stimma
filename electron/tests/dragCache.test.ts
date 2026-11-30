import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import {
  DRAG_CACHE_MAX_AGE_MS,
  DragCacheInvalidatedError,
  cacheDragFile,
  clearDragCache,
  clearDragCacheSync,
  evictDragCachePaths,
  getDragCacheGeneration,
  pruneDragCache,
} from '../src/dragCache.ts'

const dirs: string[] = []
function tempDir() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'drag-cache-test-'))
  dirs.push(dir)
  return dir
}
test.after(() => {
  for (const dir of dirs) fs.rmSync(dir, { recursive: true, force: true })
})

test('repeat drags of the same file reuse one copy', async () => {
  const dir = tempDir()
  const data = new TextEncoder().encode('pixels')
  const first = await cacheDragFile(dir, 'shot.png', data)
  const second = await cacheDragFile(dir, 'shot.png', data)
  assert.equal(first, second)
  assert.equal(path.basename(first), 'shot.png')
  assert.equal(fs.readFileSync(first, 'utf8'), 'pixels')
  assert.equal(fs.readdirSync(path.join(dir, 'stimma-drag')).length, 1)
  const other = await cacheDragFile(dir, 'shot.png', new TextEncoder().encode('other'))
  assert.notEqual(other, first)
})

test('rejects filenames that escape the cache', async () => {
  const dir = tempDir()
  const target = await cacheDragFile(dir, '../../etc/passwd', new Uint8Array([1]))
  assert.ok(target.startsWith(path.join(dir, 'stimma-drag')))
  await assert.rejects(cacheDragFile(dir, '..', new Uint8Array([1])), /Invalid/)
})

test('prunes stale copies and legacy per-drag directories, keeps fresh ones', async () => {
  const dir = tempDir()
  const fresh = await cacheDragFile(dir, 'fresh.png', new Uint8Array([1]))
  const stale = await cacheDragFile(dir, 'stale.png', new Uint8Array([2]))
  const legacy = path.join(dir, 'stimma-drag-AbC123')
  fs.mkdirSync(legacy)
  fs.writeFileSync(path.join(legacy, 'old.mp4'), 'x')
  const unrelated = path.join(dir, 'something-else')
  fs.mkdirSync(unrelated)
  const old = new Date(Date.now() - DRAG_CACHE_MAX_AGE_MS - 60_000)
  for (const p of [path.dirname(stale), legacy, unrelated]) fs.utimesSync(p, old, old)

  await pruneDragCache(dir)

  assert.ok(fs.existsSync(fresh))
  assert.ok(!fs.existsSync(path.dirname(stale)))
  assert.ok(!fs.existsSync(legacy))
  assert.ok(fs.existsSync(unrelated))
})

test('evictDragCachePaths deletes only targeted entries strictly inside stimma-drag', async () => {
  const dir = tempDir()
  const a = await cacheDragFile(dir, 'a.png', new Uint8Array([1]))
  const b = await cacheDragFile(dir, 'b.png', new Uint8Array([2]))
  const outside = path.join(dir, 'keep-me.txt')
  fs.writeFileSync(outside, 'safe')

  const removed = await evictDragCachePaths(dir, [a, outside, path.join(dir, 'stimma-drag', '..', 'keep-me.txt')])
  assert.equal(removed, 1)
  assert.ok(!fs.existsSync(path.dirname(a)))
  assert.ok(fs.existsSync(b))
  assert.ok(fs.existsSync(outside))
})

test('clearDragCache and clearDragCacheSync wipe stimma-drag and legacy dirs while sparing unrelated files', async () => {
  const dir = tempDir()
  const cached = await cacheDragFile(dir, 'secret.png', new Uint8Array([9]))
  const legacy = path.join(dir, 'stimma-drag-legacy1')
  fs.mkdirSync(legacy)
  fs.writeFileSync(path.join(legacy, 'old.png'), 'x')
  const unrelated = path.join(dir, 'other-app')
  fs.mkdirSync(unrelated)

  await clearDragCache(dir)
  assert.ok(!fs.existsSync(cached))
  assert.ok(!fs.existsSync(path.join(dir, 'stimma-drag')))
  assert.ok(!fs.existsSync(legacy))
  assert.ok(fs.existsSync(unrelated))

  const cached2 = await cacheDragFile(dir, 'secret2.png', new Uint8Array([8]))
  const legacy2 = path.join(dir, 'stimma-drag-legacy2')
  fs.mkdirSync(legacy2)
  clearDragCacheSync(dir)
  assert.ok(!fs.existsSync(cached2))
  assert.ok(!fs.existsSync(path.join(dir, 'stimma-drag')))
  assert.ok(!fs.existsSync(legacy2))
  assert.ok(fs.existsSync(unrelated))
})

test('S15: rejects stale dragCache writes across clearDragCache and serializes concurrent wipe', async () => {
  const dir = tempDir()
  const genBeforeClear = getDragCacheGeneration()
  await clearDragCache(dir)
  assert.ok(getDragCacheGeneration() > genBeforeClear)

  await assert.rejects(
    cacheDragFile(dir, 'late.png', new Uint8Array([7, 7, 7]), genBeforeClear),
    (err: unknown) => err instanceof DragCacheInvalidatedError,
  )
  assert.ok(!fs.existsSync(path.join(dir, 'stimma-drag')))

  // Same for synchronous wipe (will-quit path).
  const genBeforeSync = getDragCacheGeneration()
  clearDragCacheSync(dir)
  assert.ok(getDragCacheGeneration() > genBeforeSync)
  await assert.rejects(
    cacheDragFile(dir, 'late2.png', new Uint8Array([6, 6, 6]), genBeforeSync),
    (err: unknown) => err instanceof DragCacheInvalidatedError,
  )
  assert.ok(!fs.existsSync(path.join(dir, 'stimma-drag')))

  // Concurrent write followed immediately by clearDragCache must end with empty disk cache.
  const currentGen = getDragCacheGeneration()
  const writePromise = cacheDragFile(dir, 'race.png', new Uint8Array([1, 2, 3, 4]), currentGen)
  const clearPromise = clearDragCache(dir)
  const [writeOutcome] = await Promise.allSettled([writePromise, clearPromise])
  assert.ok(writeOutcome.status === 'rejected' || writeOutcome.status === 'fulfilled')
  assert.ok(!fs.existsSync(path.join(dir, 'stimma-drag')))
})
