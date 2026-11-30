/**
 * One-time Electron privacy upgrade sweep (`privacy-sweep-v1.json`).
 *
 * On first startup after upgrading, evicts pre-Phase-2 Chromium HTTP disk cache
 * entries (cached before `Cache-Control: no-store` was enforced) across the
 * default session and any configured custom partitions, and clears stale
 * `<temp>/stimma-drag/` directories.
 *
 * Deliberately preserves cookies, localStorage, auth/PIN session state, and
 * the surgical `media-cache` (reconciled via the backend's `deletion_epoch`).
 *
 * Crash-safe and idempotent: the versioned marker in `userData` is written
 * atomically only after every sweep step succeeds.
 */

import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { clearDragCache } from './dragCache.ts'

export const PRIVACY_SWEEP_VERSION = 1
export const PRIVACY_SWEEP_MARKER_FILENAME = 'privacy-sweep-v1.json'

export interface ClearableSession {
  clearCache: () => Promise<void>
}

export interface ElectronPrivacySweepOptions {
  /** Electron `app.getPath('userData')` directory where the sweep marker lives. */
  userDataDir: string
  /** OS temp directory (`app.getPath('temp')`) holding `stimma-drag` copies. */
  tempDir: string
  /** Primary sessions (typically `[session.defaultSession]`) whose HTTP caches will be cleared. */
  sessions: ClearableSession[]
  /** Optional custom partition names to resolve and clear in addition to `sessions`. */
  customPartitions?: string[]
  /** Resolver for `customPartitions` (e.g. `session.fromPartition`). */
  fromPartition?: (partition: string) => ClearableSession
  /** Resolver for persisted partition directories discovered under `<userDataDir>/Partitions` (e.g. `session.fromPath`). */
  fromPath?: (partitionPath: string) => ClearableSession
}

export interface ElectronPrivacySweepResult {
  alreadyCompleted: boolean
  clearedSessions: number
  clearedDragCache: boolean
  markerPath: string
}

interface SweepMarkerPayload {
  version: number
  completedAt: string
}

function isMarkerComplete(markerPath: string): boolean {
  try {
    const raw = fs.readFileSync(markerPath, 'utf8')
    const parsed = JSON.parse(raw) as Partial<SweepMarkerPayload>
    return parsed?.version === PRIVACY_SWEEP_VERSION && typeof parsed.completedAt === 'string'
  } catch {
    return false
  }
}

async function writeMarkerAtomic(markerPath: string): Promise<void> {
  const dir = path.dirname(markerPath)
  await fs.promises.mkdir(dir, { recursive: true })
  const payload: SweepMarkerPayload = {
    version: PRIVACY_SWEEP_VERSION,
    completedAt: new Date().toISOString(),
  }
  const tmpPath = `${markerPath}.${crypto.randomUUID()}.tmp`
  try {
    await fs.promises.writeFile(tmpPath, JSON.stringify(payload, null, 2) + '\n', {
      encoding: 'utf8',
      mode: 0o600,
    })
    await fs.promises.rename(tmpPath, markerPath)
  } catch (error) {
    await fs.promises.rm(tmpPath, { force: true }).catch(() => {})
    throw error
  }
}

/**
 * Run the one-time Electron privacy upgrade sweep if it has not yet completed
 * for `userDataDir`.
 *
 * Only clears Chromium HTTP disk cache (`session.clearCache()`) and stale
 * `<tempDir>/stimma-drag` files; never clears cookies, localStorage, auth/PIN
 * state, or the surgical `media-cache`.
 */
export async function runElectronPrivacySweepOnce(
  options: ElectronPrivacySweepOptions,
): Promise<ElectronPrivacySweepResult> {
  const markerPath = path.join(options.userDataDir, PRIVACY_SWEEP_MARKER_FILENAME)
  if (isMarkerComplete(markerPath)) {
    return {
      alreadyCompleted: true,
      clearedSessions: 0,
      clearedDragCache: false,
      markerPath,
    }
  }

  const targets: ClearableSession[] = []
  const seen = new Set<ClearableSession>()
  const addSession = (target: ClearableSession | null | undefined) => {
    if (!target || typeof target.clearCache !== 'function' || seen.has(target)) return
    seen.add(target)
    targets.push(target)
  }

  for (const s of options.sessions) {
    addSession(s)
  }

  if (options.fromPartition && options.customPartitions?.length) {
    for (const partition of new Set(options.customPartitions)) {
      if (partition) addSession(options.fromPartition(partition))
    }
  }

  if (options.fromPath) {
    const partitionsDir = path.join(options.userDataDir, 'Partitions')
    try {
      const entries = await fs.promises.readdir(partitionsDir, { withFileTypes: true })
      for (const entry of entries) {
        if (entry.isDirectory() && entry.name && !entry.name.startsWith('.')) {
          addSession(options.fromPath(path.join(partitionsDir, entry.name)))
        }
      }
    } catch (error) {
      const code = (error as NodeJS.ErrnoException | null)?.code
      if (code !== 'ENOENT') throw error
    }
  }

  for (const target of targets) {
    await target.clearCache()
  }

  let clearedDragCache = false
  if (options.tempDir) {
    await clearDragCache(options.tempDir, { strict: true })
    clearedDragCache = true
  }

  await writeMarkerAtomic(markerPath)

  return {
    alreadyCompleted: false,
    clearedSessions: targets.length,
    clearedDragCache,
    markerPath,
  }
}
