import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test, { afterEach } from 'node:test'

import {
  PRIVACY_SWEEP_MARKER_FILENAME,
  PRIVACY_SWEEP_VERSION,
  runElectronPrivacySweepOnce,
  type ClearableSession,
} from '../src/privacySweep.ts'
import { makeScratchDir } from './scratch.mjs'

const cleanups = new Set<() => void>()

function tmpDir(): string {
  const scratch = makeScratchDir('privacy-sweep-test-')
  cleanups.add(scratch.cleanup)
  return scratch.dir
}

afterEach(() => {
  for (const fn of cleanups) fn()
  cleanups.clear()
})

test('runElectronPrivacySweepOnce clears default + custom partition caches and stimma-drag once, preserving cookies/localStorage/media-cache', async () => {
  const root = tmpDir()
  const userDataDir = path.join(root, 'chromium')
  const tempDir = path.join(root, 'tmp')
  const mediaCacheDir = path.join(root, 'media-cache')

  // Seed userData files that must NEVER be cleared (cookies, Local Storage, prefs)
  // plus sibling surgical media-cache bytes.
  fs.mkdirSync(path.join(userDataDir, 'Local Storage'), { recursive: true })
  fs.writeFileSync(path.join(userDataDir, 'Cookies'), 'cookie-bytes')
  fs.writeFileSync(path.join(userDataDir, 'Local Storage', 'leveldb.log'), 'ls-bytes')
  fs.mkdirSync(mediaCacheDir, { recursive: true })
  fs.writeFileSync(path.join(mediaCacheDir, 'entry.bin'), 'surgical-cache-bytes')

  // Seed stale drag-out files (current + legacy mkdtemp layout) and unrelated temp file.
  const dragEntry = path.join(tempDir, 'stimma-drag', 'abc123', 'photo.png')
  const legacyDrag = path.join(tempDir, 'stimma-drag-oldtmp', 'clip.mp4')
  const unrelatedTemp = path.join(tempDir, 'other-app.tmp')
  fs.mkdirSync(path.dirname(dragEntry), { recursive: true })
  fs.mkdirSync(path.dirname(legacyDrag), { recursive: true })
  fs.writeFileSync(dragEntry, 'drag-bytes')
  fs.writeFileSync(legacyDrag, 'legacy-drag-bytes')
  fs.writeFileSync(unrelatedTemp, 'keep-me')

  let defaultClears = 0
  let customClears = 0
  const defaultSession: ClearableSession = {
    async clearCache() {
      defaultClears += 1
    },
  }
  const customSession: ClearableSession = {
    async clearCache() {
      customClears += 1
    },
  }

  const first = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [defaultSession, defaultSession], // duplicate should be deduped
    customPartitions: ['persist:custom-preview'],
    fromPartition: () => customSession,
  })

  assert.equal(first.alreadyCompleted, false)
  assert.equal(first.clearedSessions, 2)
  assert.equal(first.clearedDragCache, true)
  assert.equal(defaultClears, 1)
  assert.equal(customClears, 1)

  // Drag directories wiped; unrelated temp file preserved.
  assert.equal(fs.existsSync(path.join(tempDir, 'stimma-drag')), false)
  assert.equal(fs.existsSync(path.join(tempDir, 'stimma-drag-oldtmp')), false)
  assert.equal(fs.existsSync(unrelatedTemp), true)

  // Cookies, Local Storage, and surgical media-cache untouched.
  assert.equal(fs.readFileSync(path.join(userDataDir, 'Cookies'), 'utf8'), 'cookie-bytes')
  assert.equal(
    fs.readFileSync(path.join(userDataDir, 'Local Storage', 'leveldb.log'), 'utf8'),
    'ls-bytes',
  )
  assert.equal(
    fs.readFileSync(path.join(mediaCacheDir, 'entry.bin'), 'utf8'),
    'surgical-cache-bytes',
  )

  // Marker written with expected version.
  const markerPath = path.join(userDataDir, PRIVACY_SWEEP_MARKER_FILENAME)
  assert.equal(first.markerPath, markerPath)
  const marker = JSON.parse(fs.readFileSync(markerPath, 'utf8'))
  assert.equal(marker.version, PRIVACY_SWEEP_VERSION)
  assert.equal(typeof marker.completedAt, 'string')

  // Second run is an idempotent no-op and does not clear newly created drag files.
  const freshDrag = path.join(tempDir, 'stimma-drag', 'fresh', 'new.png')
  fs.mkdirSync(path.dirname(freshDrag), { recursive: true })
  fs.writeFileSync(freshDrag, 'fresh-bytes')

  const second = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [defaultSession],
    customPartitions: ['persist:custom-preview'],
    fromPartition: () => customSession,
  })
  assert.equal(second.alreadyCompleted, true)
  assert.equal(second.clearedSessions, 0)
  assert.equal(second.clearedDragCache, false)
  assert.equal(defaultClears, 1)
  assert.equal(customClears, 1)
  assert.equal(fs.existsSync(freshDrag), true)
})

test('runElectronPrivacySweepOnce is crash-safe: does not write marker if clearCache fails, and retries cleanly', async () => {
  const root = tmpDir()
  const userDataDir = path.join(root, 'chromium')
  const tempDir = path.join(root, 'tmp')
  const markerPath = path.join(userDataDir, PRIVACY_SWEEP_MARKER_FILENAME)

  let shouldFail = true
  let calls = 0
  const flakySession: ClearableSession = {
    async clearCache() {
      calls += 1
      if (shouldFail) throw new Error('simulated Chromium cache error')
    },
  }

  await assert.rejects(
    () =>
      runElectronPrivacySweepOnce({
        userDataDir,
        tempDir,
        sessions: [flakySession],
      }),
    /simulated Chromium cache error/,
  )
  assert.equal(calls, 1)
  assert.equal(fs.existsSync(markerPath), false)

  // Retry succeeds and writes the marker.
  shouldFail = false
  const retry = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [flakySession],
  })
  assert.equal(retry.alreadyCompleted, false)
  assert.equal(retry.clearedSessions, 1)
  assert.equal(calls, 2)
  assert.equal(fs.existsSync(markerPath), true)
})

test('runElectronPrivacySweepOnce re-runs if existing marker file is corrupt/truncated', async () => {
  const root = tmpDir()
  const userDataDir = path.join(root, 'chromium')
  const tempDir = path.join(root, 'tmp')
  fs.mkdirSync(userDataDir, { recursive: true })
  const markerPath = path.join(userDataDir, PRIVACY_SWEEP_MARKER_FILENAME)
  fs.writeFileSync(markerPath, '{corrupt')

  let cleared = 0
  const result = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [
      {
        async clearCache() {
          cleared += 1
        },
      },
    ],
  })
  assert.equal(result.alreadyCompleted, false)
  assert.equal(cleared, 1)
  const parsed = JSON.parse(fs.readFileSync(markerPath, 'utf8'))
  assert.equal(parsed.version, PRIVACY_SWEEP_VERSION)
})

test('runElectronPrivacySweepOnce auto-discovers persisted partitions under userData/Partitions via fromPath', async () => {
  const root = tmpDir()
  const userDataDir = path.join(root, 'chromium')
  const tempDir = path.join(root, 'tmp')
  const partA = path.join(userDataDir, 'Partitions', 'custom-a')
  const partSpaced = path.join(userDataDir, 'Partitions', 'my%20space%20partition')
  fs.mkdirSync(path.join(partA, 'Cache'), { recursive: true })
  fs.mkdirSync(path.join(partSpaced, 'Cache'), { recursive: true })

  const clearedPaths: string[] = []
  let defaultClears = 0
  const result = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [
      {
        async clearCache() {
          defaultClears += 1
        },
      },
    ],
    fromPath: (partitionPath) => ({
      async clearCache() {
        clearedPaths.push(partitionPath)
      },
    }),
  })

  assert.equal(result.alreadyCompleted, false)
  assert.equal(defaultClears, 1)
  assert.deepEqual(clearedPaths.sort(), [partA, partSpaced].sort())
  assert.equal(result.clearedSessions, 3)
  assert.equal(fs.existsSync(result.markerPath), true)
})

test('runElectronPrivacySweepOnce does not write marker if strict drag-cache removal fails', async (t) => {
  const root = tmpDir()
  const userDataDir = path.join(root, 'chromium')
  const tempDir = path.join(root, 'tmp')
  const dragRoot = path.join(tempDir, 'stimma-drag')
  const dragFile = path.join(dragRoot, 'abc', 'stale.png')
  fs.mkdirSync(path.dirname(dragFile), { recursive: true })
  fs.writeFileSync(dragFile, 'bytes')

  // Simulate a filesystem failure during rm without relying on OS permission quirks (e.g. running as root).
  const origRm = fs.promises.rm
  let failRm = true
  t.after(() => {
    fs.promises.rm = origRm
  })
  fs.promises.rm = (async (target: fs.PathLike, options?: fs.RmOptions) => {
    if (failRm && String(target).includes('stimma-drag')) {
      throw Object.assign(new Error('EBUSY: drag file in use'), { code: 'EBUSY' })
    }
    return origRm(target, options)
  }) as typeof fs.promises.rm

  const markerPath = path.join(userDataDir, PRIVACY_SWEEP_MARKER_FILENAME)
  await assert.rejects(
    () =>
      runElectronPrivacySweepOnce({
        userDataDir,
        tempDir,
        sessions: [{ async clearCache() {} }],
      }),
    /EBUSY/,
  )
  assert.equal(fs.existsSync(markerPath), false)

  // Retry succeeds once the drag file is unlocked.
  failRm = false
  const retry = await runElectronPrivacySweepOnce({
    userDataDir,
    tempDir,
    sessions: [{ async clearCache() {} }],
  })
  assert.equal(retry.alreadyCompleted, false)
  assert.equal(retry.clearedDragCache, true)
  assert.equal(fs.existsSync(dragRoot), false)
  assert.equal(fs.existsSync(markerPath), true)
})

