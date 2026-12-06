import assert from 'node:assert/strict'
import test from 'node:test'
import { ref } from 'vue'

import {
  _resetChatLiveStateForTests,
  applyEditableQueueOrder,
  applyQueueSnapshot,
  getQueueConnectionEpoch,
  getQueueWsRevision,
  isEditableQueuedMessage,
  latestEditableQueuedMessage,
  resetAllQueueVersions,
  useChatLiveState,
  type QueuedMessage,
} from './useChatLiveState.ts'

// Vue warns about onUnmounted outside a component; that's fine here.
const quiet = () => {
  const warn = console.warn
  console.warn = () => {}
  return () => { console.warn = warn }
}

test('two views of one chat share its queue and sending flag', () => {
  _resetChatLiveStateForTests()
  const restore = quiet()
  const full = useChatLiveState(ref(7))
  const small = useChatLiveState(ref(7))
  restore()
  full.messageQueue.value = [{ id: 'q1', text: 'then crop', attachments: [], mode: 'queue', steering: false }]
  assert.equal(small.messageQueue.value.length, 1)
  small.sending.value = true
  assert.equal(full.sending.value, true)
})

test('only the view in sight owns the queue; out of sight steps back', () => {
  _resetChatLiveStateForTests()
  const restore = quiet()
  const full = useChatLiveState(ref(7))
  const small = useChatLiveState(ref(7))
  restore()
  full.claim()
  small.stepBack()
  assert.equal(full.isOwner.value, true)
  assert.equal(small.isOwner.value, false)
  // The full view goes into the cache and the dock window opens.
  full.stepBack()
  small.claim()
  assert.equal(small.isOwner.value, true)
  assert.equal(full.isOwner.value, false)
  // The dock window closes: the cached full view still drains.
  small.release()
  assert.equal(full.isOwner.value, true)
  assert.equal(full.heldElsewhere(7), false)
})

test('a view switching chats takes its hold with it', async () => {
  _resetChatLiveStateForTests()
  const restore = quiet()
  const id = ref<number | null>(1)
  const view = useChatLiveState(id)
  const other = useChatLiveState(ref(1))
  restore()
  view.claim()
  other.stepBack()
  id.value = 2
  await Promise.resolve()
  assert.equal(view.isOwner.value, true)
  assert.equal(other.isOwner.value, true)
  assert.equal(view.heldElsewhere(1), true)
})

test('latestEditableQueuedMessage skips in-flight steers and picks last editable item', () => {
  const items: QueuedMessage[] = [
    { id: 's1', text: 'active steer', attachments: [], mode: 'steer', steering: true, editable: false },
    { id: 'q1', text: 'first queued', attachments: [], mode: 'queue', steering: false, editable: true },
    { id: 'q2', text: 'second queued', attachments: [], mode: 'queue', steering: false, editable: true },
    { id: 's2', text: 'another steer', attachments: [], mode: 'steer', steering: true, editable: false },
  ]
  assert.equal(isEditableQueuedMessage(items[0]), false)
  assert.equal(isEditableQueuedMessage(items[1]), true)
  assert.equal(latestEditableQueuedMessage(items)?.id, 'q2')
  assert.equal(latestEditableQueuedMessage([items[0], items[3]]), null)
})

test('applyEditableQueueOrder reorders editable items while pinning non-editable steers in place', () => {
  const items: QueuedMessage[] = [
    { id: 's1', text: 'steering', attachments: [], mode: 'steer', steering: true, editable: false },
    { id: 'q1', text: 'one', attachments: [], mode: 'queue', steering: false, editable: true },
    { id: 'q2', text: 'two', attachments: [], mode: 'queue', steering: false, editable: true },
    { id: 'q3', text: 'three', attachments: [], mode: 'queue', steering: false, editable: true },
  ]
  const reordered = applyEditableQueueOrder(items, ['q3', 'q1', 'q2'])
  assert.deepEqual(reordered.map(m => m.id), ['s1', 'q3', 'q1', 'q2'])
})

test('applyQueueSnapshot rejects stale HTTP responses after newer WS updates, reconnects, and isolates scopes', () => {
  _resetChatLiveStateForTests()
  const restore = quiet()
  const scopeA = 'http://a|p1|db1'
  const scopeB = 'http://a|p2|db2'
  const viewA = useChatLiveState(ref(7), () => scopeA)
  const viewA2 = useChatLiveState(ref(8), () => scopeA)
  const viewB = useChatLiveState(ref(7), () => scopeB)
  restore()

  const q1: QueuedMessage = { id: 'q1', text: 'queued', attachments: [], mode: 'queue', steering: false, editable: true }
  const q2: QueuedMessage = { id: 'q2', text: 'other profile', attachments: [], mode: 'queue', steering: false, editable: true }

  const preReconnectEpoch = getQueueConnectionEpoch()
  const revBefore = getQueueWsRevision(7, scopeA)
  // Newer WS broadcast removes claimed item (version 5).
  assert.equal(applyQueueSnapshot(7, scopeA, [], { version: 5, fromWs: true }), true)
  assert.equal(applyQueueSnapshot(8, scopeA, [q1], { version: 9, fromWs: true }), true)
  assert.equal(getQueueWsRevision(7, scopeA), revBefore + 1)
  assert.deepEqual(viewA.messageQueue.value, [])

  // Delayed HTTP response from version 4 must NOT re-insert q1.
  assert.equal(applyQueueSnapshot(7, scopeA, [q1], { version: 4, minWsRevision: revBefore, epoch: preReconnectEpoch }), false)
  assert.deepEqual(viewA.messageQueue.value, [])

  // Unversioned delayed HTTP response captured before WS update is also rejected.
  assert.equal(applyQueueSnapshot(7, scopeA, [q1], { minWsRevision: revBefore, epoch: preReconnectEpoch }), false)
  assert.deepEqual(viewA.messageQueue.value, [])

  // Another profile with the same chat id is unaffected and keeps its own version counter.
  assert.equal(applyQueueSnapshot(7, scopeB, [q2], { version: 1, fromWs: true }), true)
  assert.deepEqual(viewB.messageQueue.value.map(m => m.id), ['q2'])
  assert.deepEqual(viewA.messageQueue.value, [])

  // WebSocket reconnect (backend restart) resets all cached versions and bumps connection epoch.
  resetAllQueueVersions()
  const postReconnectEpoch = getQueueConnectionEpoch()
  assert.equal(postReconnectEpoch, preReconnectEpoch + 1)
  assert.equal(applyQueueSnapshot(7, scopeA, [], { version: 1, epoch: postReconnectEpoch }), true)
  assert.equal(applyQueueSnapshot(8, scopeA, [], { version: 1, epoch: postReconnectEpoch }), true)

  // A late pre-reconnect HTTP response carrying a higher version (9) must NOT resurrect q1
  // or poison the post-reconnect counter for version 2.
  assert.equal(applyQueueSnapshot(7, scopeA, [q1], { version: 9, epoch: preReconnectEpoch }), false)
  assert.deepEqual(viewA.messageQueue.value, [])
  assert.equal(applyQueueSnapshot(7, scopeA, [q1], { version: 2, epoch: postReconnectEpoch }), true)
  assert.deepEqual(viewA.messageQueue.value.map(m => m.id), ['q1'])
  assert.deepEqual(viewA2.messageQueue.value, [])
})
