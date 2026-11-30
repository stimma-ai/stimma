import assert from 'node:assert/strict'
import test from 'node:test'

import {
  PRIVACY_SWEEP_MARKER_KEY,
  PRIVACY_SWEEP_VERSION,
  isSweepableBlobDocKey,
  isSweepableLocalStorageDocKey,
  runFrontendPrivacySweepOnce,
  type SweepBlobStoreLike,
  type SweepStorageLike,
} from './privacySweep.ts'

function createMemoryStorage(initial: Record<string, string> = {}): {
  storage: SweepStorageLike
  entries: Map<string, string>
} {
  const entries = new Map<string, string>(Object.entries(initial))
  const storage: SweepStorageLike = {
    get length() {
      return entries.size
    },
    key(index: number) {
      return [...entries.keys()][index] ?? null
    },
    getItem(key: string) {
      return entries.get(key) ?? null
    },
    setItem(key: string, value: string) {
      entries.set(key, value)
    },
    removeItem(key: string) {
      entries.delete(key)
    },
  }
  return { storage, entries }
}

function createMemoryBlobStore(initial: Record<string, unknown> = {}): {
  blobStore: SweepBlobStoreLike
  blobs: Map<string, unknown>
  listCalls: () => number
} {
  const blobs = new Map<string, unknown>(Object.entries(initial))
  let calls = 0
  const blobStore: SweepBlobStoreLike = {
    async listBlobKeys() {
      calls += 1
      return [...blobs.keys()]
    },
    async deleteBlob(key: string) {
      blobs.delete(key)
    },
  }
  return { blobStore, blobs, listCalls: () => calls }
}

function makeScopedHelpers(profileId: string, dbGuid: string) {
  const base = 'stimma_debug_default'
  const makeProfileKey = (...parts: (string | number)[]) =>
    `${base}_${profileId}_${parts.join('_')}`
  const resolveDocKey = (fullKey: string): string | null => {
    for (const token of [profileId, dbGuid, 'global']) {
      const prefix = `${base}_${token}_`
      if (fullKey.startsWith(prefix)) return fullKey.slice(prefix.length)
    }
    return null
  }
  return { base, makeProfileKey, resolveDocKey }
}

test('isSweepableLocalStorageDocKey and isSweepableBlobDocKey classify migrated/legacy vs device keys accurately', () => {
  for (const key of [
    'workspace_tabs',
    'tool_comfyui_flux__i_7_state',
    'tool_comfyui_flux_state',
    'tool_comfyui_flux__i_7_global',
    'lorapool_comfyui:flux',
    'chat_42_draft',
    'chat_42_draft_v2',
    'flow_3_program_draft',
    'global_search_recents',
  ]) {
    assert.equal(isSweepableLocalStorageDocKey(key), true, `expected sweepable: ${key}`)
  }

  for (const key of [
    'sidebar_width',
    'workspace_tabs_last_library_route',
    'workspace_migrated',
    'workspace_blobs_migrated',
    'workspace_client_id',
    'stimma_privacy_sweep_v1',
    'pin_cache',
    'last_route',
    'tool_comfyui_flux__i_7_pending_input',
    'tool_comfyui_flux__i_7_pending_generation',
    'tool_comfyui_flux__i_7_pending_generation_mask',
  ]) {
    assert.equal(isSweepableLocalStorageDocKey(key), false, `expected preserved: ${key}`)
  }

  assert.equal(isSweepableBlobDocKey('tool_comfyui_flux__i_7_mask'), true)
  assert.equal(isSweepableBlobDocKey('tool_comfyui_flux__i_7_paint_0'), true)
  assert.equal(isSweepableBlobDocKey('tool_comfyui_flux_mask'), true)
  assert.equal(isSweepableBlobDocKey('tool_comfyui_flux_paint_1'), true)
  assert.equal(isSweepableBlobDocKey('tool_comfyui_flux__i_7_pending_generation_mask'), false)
})

test('runFrontendPrivacySweepOnce scrubs legacy pre-A9 localStorage and IndexedDB stimma-blobs once while preserving device keys and other profiles', async () => {
  const { base, makeProfileKey, resolveDocKey } = makeScopedHelpers('profileA', 'dbGuidA')
  const P = `${base}_profileA_`
  const D = `${base}_dbGuidA_`
  const OTHER = `${base}_profileB_`

  const { storage, entries } = createMemoryStorage({
    // Migration markers for already-migrated pre-A9 install
    [`${P}workspace_migrated`]: 'claimed',
    [`${P}workspace_blobs_migrated`]: '1',
    // Migrated + legacy keys that must be scrubbed
    [`${P}workspace_tabs`]: '[{"id":"chat:1"}]',
    [`${P}tool_comfyui_flux__i_7_state`]: '{"prompt":"secret pre-A9 prompt"}',
    [`${P}tool_comfyui_flux_state`]: '{"prompt":"pre-instance leftover"}',
    [`${P}tool_comfyui_flux__i_7_global`]: '{"prompt":"retired duplicate"}',
    [`${P}lorapool_comfyui:flux`]: '{"groups":[]}',
    [`${D}chat_12_draft`]: '{"text":"deleted chat draft"}',
    [`${D}chat_12_draft_extra`]: '{"text":"legacy suffixed draft"}',
    [`${P}global_search_recents`]: '["deleted query"]',
    // Device-only keys that must be preserved
    [`${P}sidebar_width`]: '340',
    [`${P}workspace_tabs_last_library_route`]: '/browse',
    [`${P}pin_cache`]: 'hash',
    [`${D}tool_comfyui_flux__i_7_pending_input`]: '{"input":1}',
    'stimma:deletion_epoch:dbGuidA': '5',
    // Other profile's storage must stay completely untouched
    [`${OTHER}workspace_tabs`]: '[{"id":"chat:9"}]',
    [`${OTHER}tool_comfyui_flux__i_9_state`]: '{"prompt":"other profile"}',
  })

  const { blobStore, blobs, listCalls } = createMemoryBlobStore({
    [`${D}tool_comfyui_flux__i_7_mask`]: 'data:image/png;base64,OLDMASK',
    [`${D}tool_comfyui_flux__i_7_paint_0`]: 'data:image/png;base64,OLDPAINT',
    [`${D}tool_comfyui_flux_mask`]: 'data:image/png;base64,PREINSTANCE',
    [`${D}tool_comfyui_flux__i_7_pending_generation_mask`]: 'data:image/png;base64,PENDING',
    [`${OTHER}tool_comfyui_flux__i_9_mask`]: 'data:image/png;base64,OTHERPROFILE',
  })

  const first = await runFrontendPrivacySweepOnce({
    storage,
    makeProfileKey,
    resolveDocKey,
    blobStore,
  })

  assert.equal(first.alreadyCompleted, false)
  assert.equal(first.skipped, null)
  assert.equal(first.removedLocalStorageKeys, 8)
  assert.equal(first.removedBlobs, 3)

  // Scrubbed keys are gone
  assert.equal(entries.has(`${P}workspace_tabs`), false)
  assert.equal(entries.has(`${P}tool_comfyui_flux__i_7_state`), false)
  assert.equal(entries.has(`${P}tool_comfyui_flux_state`), false)
  assert.equal(entries.has(`${P}tool_comfyui_flux__i_7_global`), false)
  assert.equal(entries.has(`${P}lorapool_comfyui:flux`), false)
  assert.equal(entries.has(`${D}chat_12_draft`), false)
  assert.equal(entries.has(`${D}chat_12_draft_extra`), false)
  assert.equal(entries.has(`${P}global_search_recents`), false)

  // Device-only keys and other profile's keys preserved
  assert.equal(entries.get(`${P}workspace_migrated`), 'claimed')
  assert.equal(entries.get(`${P}workspace_blobs_migrated`), '1')
  assert.equal(entries.get(`${P}sidebar_width`), '340')
  assert.equal(entries.get(`${P}workspace_tabs_last_library_route`), '/browse')
  assert.equal(entries.get(`${P}pin_cache`), 'hash')
  assert.equal(entries.get(`${D}tool_comfyui_flux__i_7_pending_input`), '{"input":1}')
  assert.equal(entries.get('stimma:deletion_epoch:dbGuidA'), '5')
  assert.equal(entries.get(`${OTHER}workspace_tabs`), '[{"id":"chat:9"}]')
  assert.equal(entries.get(`${OTHER}tool_comfyui_flux__i_9_state`), '{"prompt":"other profile"}')

  // IndexedDB blobs scrubbed for current profile, preserved for pending mask & other profile
  assert.equal(blobs.has(`${D}tool_comfyui_flux__i_7_mask`), false)
  assert.equal(blobs.has(`${D}tool_comfyui_flux__i_7_paint_0`), false)
  assert.equal(blobs.has(`${D}tool_comfyui_flux_mask`), false)
  assert.equal(blobs.has(`${D}tool_comfyui_flux__i_7_pending_generation_mask`), true)
  assert.equal(blobs.has(`${OTHER}tool_comfyui_flux__i_9_mask`), true)

  // Marker written with version
  const markerRaw = entries.get(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY))
  assert.ok(markerRaw)
  const marker = JSON.parse(markerRaw)
  assert.equal(marker.version, PRIVACY_SWEEP_VERSION)

  // Second run is a fast idempotent no-op (does not even touch IndexedDB)
  const callsBefore = listCalls()
  const second = await runFrontendPrivacySweepOnce({
    storage,
    makeProfileKey,
    resolveDocKey,
    blobStore,
  })
  assert.equal(second.alreadyCompleted, true)
  assert.equal(second.removedLocalStorageKeys, 0)
  assert.equal(second.removedBlobs, 0)
  assert.equal(listCalls(), callsBefore)
})

test('runFrontendPrivacySweepOnce skips without writing marker before migration and blob upload complete', async () => {
  const { base, makeProfileKey, resolveDocKey } = makeScopedHelpers('profileA', 'dbGuidA')
  const P = `${base}_profileA_`
  const D = `${base}_dbGuidA_`

  const { storage, entries } = createMemoryStorage({
    [`${P}workspace_tabs`]: '[{"id":"chat:1"}]',
  })
  const { blobStore, blobs } = createMemoryBlobStore({
    [`${D}tool_comfyui_flux__i_7_mask`]: 'data:image/png;base64,KEEP',
  })

  // Not migrated yet -> must not delete unmigrated local state or write marker.
  const r1 = await runFrontendPrivacySweepOnce({ storage, makeProfileKey, resolveDocKey, blobStore })
  assert.equal(r1.skipped, 'not_migrated')
  assert.equal(entries.has(`${P}workspace_tabs`), true)
  assert.equal(blobs.has(`${D}tool_comfyui_flux__i_7_mask`), true)
  assert.equal(entries.has(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)), false)

  // Claimed but blobs not yet uploaded -> must wait before scrubbing.
  entries.set(`${P}workspace_migrated`, 'claimed')
  const r2 = await runFrontendPrivacySweepOnce({ storage, makeProfileKey, resolveDocKey, blobStore })
  assert.equal(r2.skipped, 'blobs_not_migrated')
  assert.equal(entries.has(`${P}workspace_tabs`), true)
  assert.equal(blobs.has(`${D}tool_comfyui_flux__i_7_mask`), true)
  assert.equal(entries.has(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)), false)

  // Archived migration (did not win claim) -> safe to scrub immediately without workspace_blobs_migrated.
  entries.set(`${P}workspace_migrated`, 'archived')
  const r3 = await runFrontendPrivacySweepOnce({ storage, makeProfileKey, resolveDocKey, blobStore })
  assert.equal(r3.alreadyCompleted, false)
  assert.equal(r3.skipped, null)
  assert.equal(r3.removedLocalStorageKeys, 1)
  assert.equal(r3.removedBlobs, 1)
  assert.equal(entries.has(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)), true)
})

test('runFrontendPrivacySweepOnce is crash-safe: does not write marker if IndexedDB fails, and retries cleanly', async () => {
  const { base, makeProfileKey, resolveDocKey } = makeScopedHelpers('profileA', 'dbGuidA')
  const P = `${base}_profileA_`
  const D = `${base}_dbGuidA_`

  const { storage, entries } = createMemoryStorage({
    [`${P}workspace_migrated`]: 'claimed',
    [`${P}workspace_blobs_migrated`]: '1',
    [`${P}tool_comfyui_flux__i_7_state`]: '{"prompt":"old"}',
  })

  const remainingBlobs = new Map<string, string>([
    [`${D}tool_comfyui_flux__i_7_mask`, 'blob-bytes'],
  ])
  let failIdb = true
  const flakyBlobStore: SweepBlobStoreLike = {
    async listBlobKeys() {
      if (failIdb) throw new Error('IDB temporarily unavailable')
      return [...remainingBlobs.keys()]
    },
    async deleteBlob(key: string) {
      remainingBlobs.delete(key)
    },
  }

  await assert.rejects(
    () =>
      runFrontendPrivacySweepOnce({
        storage,
        makeProfileKey,
        resolveDocKey,
        blobStore: flakyBlobStore,
      }),
    /IDB temporarily unavailable/,
  )
  assert.equal(entries.has(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)), false)
  assert.equal(remainingBlobs.size, 1)

  // Retry succeeds, removes the remaining blob, and writes the marker.
  failIdb = false
  const retry = await runFrontendPrivacySweepOnce({
    storage,
    makeProfileKey,
    resolveDocKey,
    blobStore: flakyBlobStore,
  })
  assert.equal(retry.alreadyCompleted, false)
  assert.equal(retry.removedBlobs, 1)
  assert.equal(remainingBlobs.size, 0)
  assert.equal(entries.has(makeProfileKey(PRIVACY_SWEEP_MARKER_KEY)), true)
})

test('runFrontendPrivacySweepOnce aborts cleanly on profile switch across IndexedDB awaits without touching profile B or marking profile A done', async () => {
  const { base, makeProfileKey: makeKeyA, resolveDocKey: resolveA } = makeScopedHelpers('profileA', 'dbGuidA')
  const PA = `${base}_profileA_`
  const DA = `${base}_dbGuidA_`
  const DB = `${base}_dbGuidB_`

  const { storage, entries } = createMemoryStorage({
    [`${PA}workspace_migrated`]: 'claimed',
    [`${PA}workspace_blobs_migrated`]: '1',
    [`${PA}tool_comfyui_flux__i_7_state`]: '{"prompt":"a"}',
  })

  const blobs = new Map<string, string>([
    [`${DA}tool_comfyui_flux__i_7_mask`, 'blob-a'],
    [`${DB}tool_comfyui_flux__i_9_mask`, 'blob-b'],
  ])

  let active = true
  let releaseList!: () => void
  const listGate = new Promise<void>(resolve => {
    releaseList = resolve
  })

  const blobStore: SweepBlobStoreLike = {
    async listBlobKeys() {
      await listGate
      return [...blobs.keys()]
    },
    async deleteBlob(key: string) {
      blobs.delete(key)
    },
  }

  const pending = runFrontendPrivacySweepOnce({
    storage,
    makeProfileKey: makeKeyA,
    resolveDocKey: resolveA,
    shouldContinue: () => active,
    blobStore,
  })

  // Simulate switching from profile A to profile B while listBlobKeys() is in flight.
  active = false
  releaseList()

  const result = await pending
  assert.equal(result.skipped, 'cancelled')
  assert.equal(result.removedBlobs, 0)
  assert.equal(blobs.has(`${DA}tool_comfyui_flux__i_7_mask`), true)
  assert.equal(blobs.has(`${DB}tool_comfyui_flux__i_9_mask`), true)
  assert.equal(entries.has(makeKeyA(PRIVACY_SWEEP_MARKER_KEY)), false)

  // Returning to profile A finishes A's blobs while leaving profile B's blob untouched.
  active = true
  const resumed = await runFrontendPrivacySweepOnce({
    storage,
    makeProfileKey: makeKeyA,
    resolveDocKey: resolveA,
    shouldContinue: () => active,
    blobStore,
  })
  assert.equal(resumed.skipped, null)
  assert.equal(resumed.removedBlobs, 1)
  assert.equal(blobs.has(`${DA}tool_comfyui_flux__i_7_mask`), false)
  assert.equal(blobs.has(`${DB}tool_comfyui_flux__i_9_mask`), true)
  assert.equal(entries.has(makeKeyA(PRIVACY_SWEEP_MARKER_KEY)), true)
})

