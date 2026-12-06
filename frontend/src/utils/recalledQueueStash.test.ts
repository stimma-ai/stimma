import assert from 'node:assert/strict'
import test from 'node:test'

import {
  beginInFlightRecall,
  claimRecallForRestore,
  confirmRecalledId,
  consumeRecalledStash,
  endInFlightRecall,
  getPendingRecallToken,
  pendingRecallIds,
  reconcilePendingRecalls,
  removeRecalledStashById,
  upsertRecalledStash,
} from './recalledQueueStash.ts'

function memoryStorage() {
  const map = new Map<string, string>()
  return {
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => { map.set(k, v) },
    removeItem: (k: string) => { map.delete(k) },
    size: () => map.size,
  }
}

test('confirmed recall entries consume once and clear storage', () => {
  const storage = memoryStorage()
  const key = 'stimma_dbA_chat_1_draft'
  upsertRecalledStash(key, {
    id: 'q1',
    text: 'Recalled body',
    attachments: [{ media_id: 7 }],
    selected_media_ids: [7, 8],
    artifact_context: { kind: 'flow', revision: 3 },
    mode: 'queue',
    steering: false,
  }, { pendingDelete: false, storage })

  const restored = consumeRecalledStash(key, { storage })
  assert.equal(restored.length, 1)
  assert.equal(restored[0].text, 'Recalled body')
  assert.deepEqual(restored[0].selected_media_ids, [7, 8])
  assert.deepEqual(restored[0].artifact_context, { kind: 'flow', revision: 3 })
  assert.equal(storage.size(), 0)
  assert.deepEqual(consumeRecalledStash(key, { storage }), [])
})

test('S12: pendingDelete journal stays intact while server reports queued/held, restores on recalled, and discards on consumed/dropped/token-mismatch', () => {
  const storage = memoryStorage()
  const key = 'stimma_dbA_chat_1_draft'
  upsertRecalledStash(key, {
    id: 'q-mid-flight',
    text: 'Committed after reload',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-1', storage })
  upsertRecalledStash(key, {
    id: 'q-picked-up',
    text: 'Claimed by agent',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-2', storage })
  upsertRecalledStash(key, {
    id: 'q-dropped',
    text: 'Explicitly deleted',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-3', storage })
  upsertRecalledStash(key, {
    id: 'q-other-tab',
    text: 'Recalled in another tab',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-4', storage })

  assert.deepEqual(pendingRecallIds(key, storage), ['q-mid-flight', 'q-picked-up', 'q-dropped', 'q-other-tab'])

  // First GET /queue after reload happens BEFORE pre-reload DELETE?recall=1 commits:
  // item is still "queued" on server -> MUST keep journal instead of discarding!
  assert.deepEqual(
    consumeRecalledStash(key, {
      itemStates: { 'q-mid-flight': { state: 'queued' }, 'q-picked-up': { state: 'held' } },
      storage,
    }),
    [],
  )
  assert.deepEqual(pendingRecallIds(key, storage), ['q-mid-flight', 'q-picked-up', 'q-dropped', 'q-other-tab'])

  // Now server reports terminal states:
  // - q-mid-flight -> recalled (matching tok-1) => restore!
  // - q-picked-up -> consumed => discard without restoring!
  // - q-dropped -> dropped => discard without restoring!
  // - q-other-tab -> recalled (different token tok-other) => discard without restoring!
  const recovered = consumeRecalledStash(key, {
    itemStates: {
      'q-mid-flight': { state: 'recalled', recall_token: 'tok-1' },
      'q-picked-up': { state: 'consumed' },
      'q-dropped': { state: 'dropped' },
      'q-other-tab': { state: 'recalled', recall_token: 'tok-other' },
    },
    storage,
  })
  assert.equal(recovered.length, 1)
  assert.equal(recovered[0].id, 'q-mid-flight')
  assert.equal(recovered[0].text, 'Committed after reload')
  assert.equal(storage.size(), 0)
})

test('S12: reconcilePendingRecalls and confirmRecalledId promote before hydration so subsequent consume restores', () => {
  const storage = memoryStorage()
  const key = 'stimma_dbA_chat_1_draft'
  upsertRecalledStash(key, {
    id: 'q-ws',
    text: 'Confirmed by WS before hydration',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-ws', storage })
  upsertRecalledStash(key, {
    id: 'q-http',
    text: 'Confirmed by HTTP item_states before hydration',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-http', storage })

  assert.equal(confirmRecalledId(key, 'q-ws', 'tok-ws', storage), true)
  reconcilePendingRecalls(key, {
    'q-http': { state: 'recalled', recall_token: 'tok-http' },
  }, storage)

  // Now workspace hydrates and consumes without needing another item_states payload.
  const restored = consumeRecalledStash(key, { storage })
  assert.deepEqual(restored.map(i => i.id), ['q-ws', 'q-http'])
  assert.equal(storage.size(), 0)
})

test('S14: shared in-flight ownership and once-only claim prevent dual-view duplicate draft insertion', () => {
  const storage = memoryStorage()
  const key = 'stimma_dbA_chat_1_draft'

  // View 1 starts recalling q1.
  assert.equal(beginInFlightRecall(key, 'q1', storage), true)
  // View 2 cannot start a concurrent recall of the same item.
  assert.equal(beginInFlightRecall(key, 'q1', storage), false)

  upsertRecalledStash(key, {
    id: 'q1',
    text: 'Shared draft message',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-1', storage })

  // While View 1's DELETE is in flight, View 2 sees neither pendingRecallIds nor WS confirmation nor consume.
  assert.deepEqual(pendingRecallIds(key, storage), [])
  assert.equal(confirmRecalledId(key, 'q1', 'tok-1', storage), false)
  assert.deepEqual(
    consumeRecalledStash(key, { itemStates: { q1: { state: 'recalled', recall_token: 'tok-1' } }, storage }),
    [],
  )

  // View 1's DELETE succeeds and atomically claims restoration once.
  assert.equal(claimRecallForRestore(key, 'q1', storage), true)
  assert.equal(claimRecallForRestore(key, 'q1', storage), false)
  endInFlightRecall(key, 'q1', storage)

  // Late WS or HTTP reconciliation in View 2 cannot restore q1 a second time.
  upsertRecalledStash(key, {
    id: 'q1',
    text: 'Shared draft message',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: false, storage })
  assert.deepEqual(consumeRecalledStash(key, { storage }), [])
  assert.equal(storage.size(), 0)
})

test('upsert promotes pendingDelete to confirmed and removeRecalledStashById clears canceled entries', () => {
  const storage = memoryStorage()
  const key = 'stimma_dbA_chat_1_draft'
  upsertRecalledStash(key, {
    id: 'q1',
    text: 'Stale snapshot',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, recallToken: 'tok-retry', storage })
  assert.equal(getPendingRecallToken(key, 'q1', storage), 'tok-retry')

  upsertRecalledStash(key, {
    id: 'q1',
    text: 'Authoritative deleted text',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: false, storage })
  assert.equal(getPendingRecallToken(key, 'q1', storage), undefined)

  const restored = consumeRecalledStash(key, { storage })
  assert.equal(restored.length, 1)
  assert.equal(restored[0].text, 'Authoritative deleted text')

  upsertRecalledStash(key, {
    id: 'q2',
    text: 'Already claimed',
    attachments: [],
    mode: 'queue',
    steering: false,
  }, { pendingDelete: true, storage })
  removeRecalledStashById(key, 'q2', storage)
  assert.equal(storage.size(), 0)
})
