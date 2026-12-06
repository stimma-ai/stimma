/**
 * A chat's live sending state, owned once per chat rather than per view.
 *
 * The same chat can be mounted twice at once: full size (a KeepAlive'd route
 * view) and small in the dock. Both show one queue of messages waiting to be
 * sent and one "sending" flag, so moving between sizes never drops a queued
 * message. Only one view, the owner, drains the queue and steers: the most
 * recently shown live view of that chat. A view going out of sight steps to
 * the back of the line (so a chat nobody is looking at still drains, as it
 * always has); unmounting leaves it.
 */
import { computed, onUnmounted, ref, watch, type Ref } from 'vue'

export interface QueuedMessage {
  id: string
  text: string
  attachments: any[]
  selected_media_ids?: number[]
  artifact_context?: Record<string, any> | null
  mode: 'queue' | 'steer'
  steering: boolean
  editable?: boolean
  held?: boolean
  position?: number
  created_at?: string | null
}

export function isEditableQueuedMessage(msg: QueuedMessage | null | undefined): boolean {
  if (!msg) return false
  if (typeof msg.editable === 'boolean') return msg.editable
  return msg.mode !== 'steer' && !msg.steering
}

export function latestEditableQueuedMessage(messages: QueuedMessage[]): QueuedMessage | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (isEditableQueuedMessage(messages[i])) return messages[i]
  }
  return null
}

/**
 * Reorder only the editable follow-up messages according to ``orderedIds`` while
 * keeping non-editable pending steers anchored at the front.
 */
export function applyEditableQueueOrder(messages: QueuedMessage[], orderedIds: string[]): QueuedMessage[] {
  const locked = messages.filter(m => !isEditableQueuedMessage(m))
  const editable = messages.filter(m => isEditableQueuedMessage(m))
  const byId = new Map(editable.map(m => [m.id, m]))
  const picked: QueuedMessage[] = []
  const seen = new Set<string>()
  for (const id of orderedIds) {
    const item = byId.get(id)
    if (item && !seen.has(id)) {
      picked.push(item)
      seen.add(id)
    }
  }
  const rest = editable.filter(m => !seen.has(m.id))
  return [...locked, ...picked, ...rest]
}

interface LiveState {
  queue: Ref<QueuedMessage[]>
  sending: Ref<boolean>
  /** Live views of this chat; the last one owns the queue. */
  holders: Ref<symbol[]>
  /** Highest server queue_version applied for this (scope, chatId); -1 until first versioned snapshot. */
  queueVersion: number
  /** Count of chat_queue_updated WS snapshots applied for this (scope, chatId). */
  wsRevision: number
}

const states = new Map<string, LiveState>()

// Chat ids are per database: `scope` names the profile and database, so the
// same id in another profile is another chat's state.
function stateFor(chatId: number | string | null, scope: string): LiveState {
  const key = `${scope}/${chatId == null ? '' : String(chatId)}`
  let state = states.get(key)
  if (!state) {
    state = {
      queue: ref<QueuedMessage[]>([]),
      sending: ref(false),
      holders: ref<symbol[]>([]),
      queueVersion: -1,
      wsRevision: 0,
    }
    states.set(key, state)
  }
  return state
}

export interface QueueSnapshotOptions {
  /** Monotonic server version emitted alongside HTTP responses and chat_queue_updated broadcasts. */
  version?: number | null
  /** True when the snapshot came from a WebSocket broadcast. */
  fromWs?: boolean
  /** WS revision observed when an unversioned HTTP request started; stale if WS advanced since. */
  minWsRevision?: number
  /** Connection generation observed when an HTTP request started; stale after WS reconnect. */
  epoch?: number
}

/** Monotonic connection generation; bumped whenever WebSocket reconnects (including backend restart). */
let queueConnectionEpoch = 0

/** Current queue connection generation. */
export function getQueueConnectionEpoch(): number {
  return queueConnectionEpoch
}

/** Current WebSocket queue revision for `(chatId, scope)`. */
export function getQueueWsRevision(chatId: number | string | null, scope: string): number {
  return stateFor(chatId, scope).wsRevision
}

/** Reset all cached server queue versions and advance the connection epoch on WebSocket (re)connect. */
export function resetAllQueueVersions(): void {
  queueConnectionEpoch += 1
  for (const state of states.values()) {
    state.queueVersion = -1
  }
}

/**
 * Apply an HTTP or WebSocket queue snapshot for `(chatId, scope)` only if it is
 * at least as fresh as the latest snapshot already applied for that chat & profile.
 * Returns true when applied, false when dropped as stale.
 */
export function applyQueueSnapshot(
  chatId: number | string | null,
  scope: string,
  items: QueuedMessage[],
  options: QueueSnapshotOptions = {},
): boolean {
  if (chatId == null) return false
  const state = stateFor(chatId, scope)
  const { version, fromWs = false, minWsRevision, epoch } = options
  if (!fromWs && typeof epoch === 'number' && epoch < queueConnectionEpoch) {
    return false
  }
  if (typeof version === 'number' && Number.isFinite(version)) {
    if (version < state.queueVersion) return false
    state.queueVersion = version
  } else if (!fromWs && typeof minWsRevision === 'number' && state.wsRevision > minWsRevision) {
    return false
  }
  if (fromWs) state.wsRevision += 1
  state.queue.value = items
  return true
}

export function useChatLiveState(chatId: Ref<number | string | null>, scope: () => string = () => '') {
  const token = Symbol('chat-view')
  const current = computed(() => stateFor(chatId.value, scope()))

  const messageQueue = computed<QueuedMessage[]>({
    get: () => current.value.queue.value,
    set: (v) => { current.value.queue.value = v },
  })
  const sending = computed<boolean>({
    get: () => current.value.sending.value,
    set: (v) => { current.value.sending.value = v },
  })

  function without(state: LiveState) {
    return state.holders.value.filter(t => t !== token)
  }
  /** This view is the one in sight: it owns the chat's queue. */
  function claim() {
    const state = current.value
    state.holders.value = [...without(state), token]
  }
  /** Out of sight but still alive: a fallback owner. */
  function stepBack() {
    const state = current.value
    state.holders.value = [token, ...without(state)]
  }
  function release(state = current.value) {
    state.holders.value = without(state)
  }
  /** Another live view still holds this chat (its queue stays with it). */
  function heldElsewhere(id: number | string | null) {
    return stateFor(id, scope()).holders.value.some(t => t !== token)
  }

  const isOwner = computed(() => {
    const holders = current.value.holders.value
    return holders.length > 0 && holders[holders.length - 1] === token
  })

  // Switching conversations moves this view's hold with it.
  watch(chatId, (_next, prev) => {
    const prevState = stateFor(prev ?? null, scope())
    const held = prevState.holders.value.includes(token)
    release(prevState)
    if (held) claim()
  })
  onUnmounted(() => release())

  return { messageQueue, sending, isOwner, claim, stepBack, release, heldElsewhere }
}

/** Test hook. */
export function _resetChatLiveStateForTests() {
  states.clear()
  queueConnectionEpoch = 0
}
