/**
 * One-time frontend privacy upgrade sweep (`stimma_privacy_sweep_v1`).
 *
 * Cleans up legacy pre-A9 post-migration copies left in `localStorage` and
 * IndexedDB `stimma-blobs` on existing installs whose workspace has already
 * migrated to the server:
 *   - `workspace_tabs`
 *   - All migrated shared workspace keys (`isMigratedKey`)
 *   - Pre-instance / retired legacy tool & chat draft keys
 *     (`tool_*_(state|active_preset|collapsed_groups|ai_prompt_expanded|ui|video_images|remix|global)`,
 *     `chat_*_draft*`)
 *   - Migrated and pre-instance mask/paint blobs in IndexedDB `stimma-blobs`
 *     (excluding transient device `*_pending_generation_mask` keys)
 *
 * Strictly preserves device-only keys (`sidebar_*`, `workspace_migrated`,
 * `workspace_blobs_migrated`, `stimma:deletion_epoch`, `pin_cache`,
 * `tool_*_pending_*`, etc.) and other profiles' storage.
 *
 * Crash-safe and idempotent: the marker is written only after both
 * `localStorage` and IndexedDB scrubs complete without error.
 */

import { isMigratedBlobKey, isMigratedKey } from './stateRegistry.ts'

export const PRIVACY_SWEEP_VERSION = 1
export const PRIVACY_SWEEP_MARKER_KEY = 'stimma_privacy_sweep_v1'

const CLAIMED = 'claimed'
const WORKSPACE_MIGRATED_NAME = 'workspace_migrated'
const WORKSPACE_BLOBS_MIGRATED_NAME = 'workspace_blobs_migrated'
const WORKSPACE_TABS_NAME = 'workspace_tabs'

/**
 * Legacy pre-instance or retired shared keys that predate `stateRegistry`'s
 * `MIGRATED` patterns (e.g. `tool_comfyui_flux_state`,
 * `tool_comfyui_flux__i_7_global`, suffixed chat drafts).
 */
const LEGACY_SHARED_STORAGE_PATTERNS: RegExp[] = [
  /^tool_.+_(state|active_preset|collapsed_groups|ai_prompt_expanded|ui|video_images|remix|global)$/,
  /^chat_.+_draft(?:_.+)?$/,
]

/**
 * Legacy pre-instance mask/paint blobs stored in IndexedDB `stimma-blobs`.
 * Excludes device-scoped transient `*_pending_generation_mask` keys.
 */
const LEGACY_SHARED_BLOB_PATTERN = /^tool_.+_(mask|paint_\d+)$/
const PENDING_GENERATION_MASK_PATTERN = /_pending_generation_mask$/

export interface SweepStorageLike {
  readonly length: number
  key(index: number): string | null
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

export interface SweepBlobStoreLike {
  listBlobKeys(): Promise<string[]>
  deleteBlob(key: string): Promise<void>
}

export interface FrontendPrivacySweepOptions {
  storage: SweepStorageLike
  makeProfileKey: (...parts: (string | number)[]) => string
  resolveDocKey: (fullKey: string) => string | null
  /** Optional IndexedDB `stimma-blobs` adapter. If omitted, IDB sweep is treated as empty. */
  blobStore?: SweepBlobStoreLike | null
  /** Optional guard checked after async steps; returning false aborts without writing the marker. */
  shouldContinue?: () => boolean
}

export interface FrontendPrivacySweepResult {
  alreadyCompleted: boolean
  skipped: 'not_migrated' | 'blobs_not_migrated' | 'cancelled' | null
  removedLocalStorageKeys: number
  removedBlobs: number
}

/**
 * Returns true if a profile/db-unprefixed document key is a migrated or legacy
 * shared workspace copy that should be removed from localStorage once
 * server migration is complete.
 */
export function isSweepableLocalStorageDocKey(docKey: string): boolean {
  if (docKey === WORKSPACE_TABS_NAME) return true
  if (isMigratedKey(docKey)) return true
  return LEGACY_SHARED_STORAGE_PATTERNS.some(pattern => pattern.test(docKey))
}

/**
 * Returns true if a profile/db-unprefixed blob key in IndexedDB `stimma-blobs`
 * is a migrated or legacy pre-instance mask/paint copy that should be scrubbed.
 */
export function isSweepableBlobDocKey(docKey: string): boolean {
  if (PENDING_GENERATION_MASK_PATTERN.test(docKey)) return false
  if (isMigratedBlobKey(docKey)) return true
  return LEGACY_SHARED_BLOB_PATTERN.test(docKey)
}

/**
 * Run the one-time frontend privacy upgrade sweep for the active profile.
 *
 * Safe to invoke on every profile activation:
 * - No-ops immediately once `stimma_privacy_sweep_v1` is set for this profile.
 * - Skips (without writing the marker) if `workspace_migrated` is not set yet,
 *   or if migration claimed the workspace and `workspace_blobs_migrated` has
 *   not finished yet.
 * - If IndexedDB fails, does not write the marker so the next launch retries.
 */
export async function runFrontendPrivacySweepOnce(
  options: FrontendPrivacySweepOptions,
): Promise<FrontendPrivacySweepResult> {
  const { storage, makeProfileKey, resolveDocKey, blobStore, shouldContinue } = options
  const canContinue = () => !shouldContinue || shouldContinue()
  const markerKey = makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)

  if (storage.getItem(markerKey) !== null) {
    return {
      alreadyCompleted: true,
      skipped: null,
      removedLocalStorageKeys: 0,
      removedBlobs: 0,
    }
  }

  const migrationState = storage.getItem(makeProfileKey(WORKSPACE_MIGRATED_NAME))
  if (migrationState === null) {
    return {
      alreadyCompleted: false,
      skipped: 'not_migrated',
      removedLocalStorageKeys: 0,
      removedBlobs: 0,
    }
  }

  if (
    migrationState === CLAIMED &&
    storage.getItem(makeProfileKey(WORKSPACE_BLOBS_MIGRATED_NAME)) === null
  ) {
    return {
      alreadyCompleted: false,
      skipped: 'blobs_not_migrated',
      removedLocalStorageKeys: 0,
      removedBlobs: 0,
    }
  }

  // 1. Collect and remove legacy/migrated localStorage keys for this profile.
  const keysToRemove: string[] = []
  const tabsKey = makeProfileKey(WORKSPACE_TABS_NAME)
  if (storage.getItem(tabsKey) !== null) {
    keysToRemove.push(tabsKey)
  }
  for (let i = 0; i < storage.length; i++) {
    const fullKey = storage.key(i)
    if (!fullKey || fullKey === tabsKey || fullKey === markerKey) continue
    const docKey = resolveDocKey(fullKey)
    if (docKey !== null && isSweepableLocalStorageDocKey(docKey)) {
      keysToRemove.push(fullKey)
    }
  }
  for (const fullKey of keysToRemove) {
    storage.removeItem(fullKey)
  }

  // 2. Scrub legacy/migrated IndexedDB `stimma-blobs` copies for this profile.
  //    Let errors propagate so the marker is NOT written on partial failure.
  let removedBlobs = 0
  if (blobStore) {
    const blobKeys = await blobStore.listBlobKeys()
    if (!canContinue()) {
      return {
        alreadyCompleted: false,
        skipped: 'cancelled',
        removedLocalStorageKeys: keysToRemove.length,
        removedBlobs,
      }
    }
    for (const fullKey of blobKeys) {
      if (!canContinue()) {
        return {
          alreadyCompleted: false,
          skipped: 'cancelled',
          removedLocalStorageKeys: keysToRemove.length,
          removedBlobs,
        }
      }
      const docKey = resolveDocKey(fullKey)
      if (docKey !== null && isSweepableBlobDocKey(docKey)) {
        await blobStore.deleteBlob(fullKey)
        removedBlobs++
      }
    }
  }

  if (!canContinue()) {
    return {
      alreadyCompleted: false,
      skipped: 'cancelled',
      removedLocalStorageKeys: keysToRemove.length,
      removedBlobs,
    }
  }

  // 3. Record completion marker only after both stores are clean.
  storage.setItem(
    markerKey,
    JSON.stringify({
      version: PRIVACY_SWEEP_VERSION,
      completedAt: new Date().toISOString(),
    }),
  )

  return {
    alreadyCompleted: false,
    skipped: null,
    removedLocalStorageKeys: keysToRemove.length,
    removedBlobs,
  }
}
