import { getCurrentScope, onScopeDispose, ref, watch, type Ref } from 'vue'
import axios from 'axios'
import { afterAgentTool, coEditedText, isPromptCleared, screenEditsSince, type CoEditedText, type ScreenEdit } from '../utils/promptAgentScreenEdits.ts'

/**
 * The tool screen's assistant, as seen from the screen.
 *
 * The conversation runs on the server as the tab's own hidden chat (kind
 * `tool_screen`, one per tool tab, keyed by `getScopeKey()`). This composable
 * claims the tab's key over the app's WebSocket, sends what the user types,
 * runs the tool calls the server sends back with the injected `runTool` (the
 * assistant operates the screen with parity to the user) and reports how each
 * turn ended. One message is sent at a time: anything typed during a turn
 * waits for the turn to end.
 */

export interface AgentToolCallRef {
  id: string
  type: 'function'
  function: { name: string; arguments: string }
}

/** One line of the conversation, rebuilt from the chat's items. */
export interface AgentMessage {
  role: 'user' | 'assistant' | 'tool'
  content?: string | null
  tool_calls?: AgentToolCallRef[]
  tool_call_id?: string
}

/** The slice of the app's WebSocket this needs (useWebSocket's own surface). */
export interface MiniAgentSocket {
  on: (event: string, handler: (data: any) => void) => () => void
  send: (event: string, data: any) => boolean
  connected: Ref<boolean>
}

export interface MiniAgentContext {
  /** Compact, live snapshot of the editor screen, sent with each message. */
  getStateContext: () => Record<string, any>
  /** Execute one tool against the frontend; return a short result string. */
  runTool: (name: string, args: any) => Promise<string> | string
  /** Called once at the start of each turn (e.g. reset per-turn snapshot state). */
  onRunStart?: () => void
  /** Called before each tool executes — lets the host snapshot lazily so that
   *  non-mutating tools (undo/redo/search) don't trigger an undo entry. */
  onBeforeTool?: (name: string) => void
  /** Project the editor is scoped to, so its model override applies. */
  getProjectId?: () => number | null
  /** The tool tab's key: one conversation per tab, the same on every device. */
  getScopeKey: () => string
  /** The profile the tab belongs to. */
  getProfileId: () => string | null
  socket: MiniAgentSocket
  /** How long to wait for the server to confirm a claim. */
  claimTimeoutMs?: number
}

const KIND = 'tool_screen'
const CLEAR_COMMANDS = new Set(['/clear', '/reset'])
const NOT_CONNECTED = "Can't reach Stimma right now. Try again in a moment."
const LOST_TURN = 'The connection dropped before the assistant finished. Try again.'
const NOT_ENDED = "Couldn't start over. Try again."
const NOT_SENT = "Couldn't send that. Try again."

export function newSessionId(): string {
  const rand = (globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2))
  return `prompt-editor-${rand}`
}

interface TurnEnd {
  outcome: 'completed' | 'canceled' | 'error' | 'abandoned'
  text?: string
  refused?: boolean
  error?: string | null
  error_code?: string | null
}

interface Turn {
  chatId: number | null
  /** The message POST has answered, so `chatId` is the turn's chat. */
  posted: boolean
  toolsRun: number
  finish: (end: TurnEnd) => void
}

function errorDetail(e: any): { message: string; code: string | null } {
  const detail = e?.response?.data?.detail
  return {
    message: (typeof detail === 'string' ? detail : detail?.message) || e?.message || 'Something went wrong. Try again.',
    code: (typeof detail === 'object' && detail?.code) || null,
  }
}

function metadataOf(item: any): Record<string, any> {
  const raw = item?.item_metadata
  if (!raw) return {}
  if (typeof raw === 'string') {
    try { return JSON.parse(raw) || {} } catch { return {} }
  }
  return raw
}

/** A chat item as a conversation line, or null for items the panel doesn't show. */
function messageOf(item: any): AgentMessage | null {
  switch (item?.item_type) {
    case 'user_message':
      return { role: 'user', content: metadataOf(item).user_text ?? item.message_text ?? '' }
    case 'assistant_message':
      return item.message_text ? { role: 'assistant', content: item.message_text } : null
    case 'tool_call':
      return {
        role: 'assistant',
        content: null,
        tool_calls: [{
          id: item.tool_call_id,
          type: 'function',
          function: { name: item.tool_name, arguments: item.tool_args ?? '{}' },
        }],
      }
    case 'tool_result':
      return { role: 'tool', tool_call_id: item.tool_call_id, content: item.tool_result ?? '' }
    default:
      return null
  }
}

export function usePromptMiniAgent(ctx: MiniAgentContext) {
  const messages = ref<AgentMessage[]>([])
  const running = ref(false)
  const error = ref<string | null>(null)
  // Discriminator for the last error, e.g. 'subscription_required' — lets the
  // UI show a CTA beside the error instead of folding the remedy into the
  // error string itself. Null for anything not specifically classified.
  const errorCode = ref<string | null>(null)
  const lastReply = ref<string>('')
  // Text that couldn't be sent, for the panel to put back in the composer.
  const unsent = ref<string>('')

  const socket = ctx.socket
  const claimTimeoutMs = ctx.claimTimeoutMs ?? 10_000
  const scopeKey = () => ctx.getScopeKey()
  const keyData = () => ({ kind: KIND, scope_key: scopeKey(), profile_id: ctx.getProfileId() ?? undefined })

  // The tab's live chat on the server (null before the first message and after it ends).
  let chatId: number | null = null
  // Chats this tab ended: whatever they still send is stale.
  const endedChats = new Set<number>()
  // Chats the server said ended (scoped_chat_ended): a message answered with one of these went nowhere.
  const goneChats = new Set<number>()
  // Stop: the chats of stopped sends, and a Stop pressed before the send's chat was known.
  // None of their tool calls run, even after the turn itself has ended.
  const stoppedChats = new Set<number>()
  let stopBeforeChat = false
  // Items of the current chat, by id, for the conversation lines.
  const items = new Map<number, AgentMessage>()

  // Ownership: this screen runs the chat's tools while it holds the tab's key.
  // Another window claiming the key takes it; this one claims it back only
  // when the user sends from here again.
  let claimed = false
  let wantClaim = true
  let claimWaiters: { resolve: (ok: boolean) => void }[] = []
  let claimError: string | null = null

  // The turn in flight, if any, and a counter that moves on every start-over:
  // work begun for an earlier conversation stops at its next step.
  let turn: Turn | null = null
  let epoch = 0
  // Events for a chat id this screen can't place yet: while a message is on
  // its way, its turn may already run in a chat this screen doesn't know (the
  // first message, or the tab's chat was replaced meanwhile: idle sweep,
  // another device, a project change). Replayed once the POST answers.
  let posting = false
  let held: { event: string; data: any }[] = []

  // Tool calls run one after another in the order they arrive.
  let toolChain: Promise<void> = Promise.resolve()
  const canceledCalls = new Set<string>()

  // The co-edited text as the assistant last knew it, so a turn can say what
  // the user changed by hand in between. Null until there's a conversation.
  let seenText: CoEditedText | null = null

  // Messages typed while a turn is in flight queue here and go one at a time.
  const pending: string[] = []
  let draining = false

  // --- Claiming the tab's key ------------------------------------------------

  function settleClaim(ok: boolean) {
    const waiters = claimWaiters
    claimWaiters = []
    for (const w of waiters) w.resolve(ok)
  }

  function sendClaim(): boolean {
    return socket.send('claim_scoped_chat', keyData())
  }

  function ensureClaimed(): Promise<boolean> {
    wantClaim = true
    if (claimed) return Promise.resolve(true)
    return new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => {
        claimWaiters = claimWaiters.filter((w) => w !== waiter)
        resolve(false)
      }, claimTimeoutMs)
      const waiter = { resolve: (ok: boolean) => { clearTimeout(timer); resolve(ok) } }
      const first = claimWaiters.length === 0
      claimWaiters.push(waiter)
      if (first && !sendClaim()) settleClaim(false)
    })
  }

  const ours = (data: any) => data?.kind === KIND && data?.scope_key === scopeKey()

  // --- Events of this tab's chat -------------------------------------------

  function forThisChat(event: string, data: any): boolean {
    const id = data?.chat_id
    if (typeof id !== 'number') return false
    if (event === 'scoped_chat_ended' && ours(data)) goneChats.add(id)
    if (endedChats.has(id)) return false
    if (id === chatId) return true
    if (posting) held.push({ event, data })
    return false
  }

  function onItem(data: any) {
    const item = data?.item
    if (!item || typeof item.id !== 'number') return
    const message = messageOf(item)
    if (!message) {
      if (!items.has(item.id)) return
      items.delete(item.id)
    } else {
      items.set(item.id, message)
    }
    messages.value = [...items.entries()].sort((a, b) => a[0] - b[0]).map(([, m]) => m)
  }

  function onToolCall(data: any) {
    const id = String(data.tool_use_id ?? '')
    const callChat = data.chat_id as number
    const callEpoch = epoch
    toolChain = toolChain.then(async () => {
      const stale = () => callEpoch !== epoch || endedChats.has(callChat) || canceledCalls.has(id)
      if (stale()) return
      if (stopBeforeChat || stoppedChats.has(callChat)) {
        // Stopped: the call isn't run, and nothing waits on it any longer than it has to.
        await axios.post(`/api/chats/${callChat}/client-tool-result`, {
          tool_use_id: id, result: "Stopped by the user, so this wasn't done.", is_error: true,
        }).catch(() => {})
        return
      }
      const name = String(data.name ?? '')
      const args = data.arguments && typeof data.arguments === 'object' ? data.arguments : {}
      const textBeforeTool = coEditedText(ctx.getStateContext())
      let result: string
      let isError = false
      try {
        ctx.onBeforeTool?.(name)
        result = (await ctx.runTool(name, args)) ?? 'ok'
      } catch (e: any) {
        result = e?.message || String(e)
        isError = true
      }
      if (turn) turn.toolsRun += 1
      if (callEpoch === epoch && seenText) {
        seenText = afterAgentTool(seenText, textBeforeTool, coEditedText(ctx.getStateContext()))
      }
      canceledCalls.delete(id)
      if (callEpoch !== epoch || endedChats.has(callChat)) return
      await axios.post(`/api/chats/${callChat}/client-tool-result`, {
        tool_use_id: id, result, is_error: isError,
      }).catch(() => {}) // a call that was canceled meanwhile answers 404: nothing waits for it
    })
  }

  function handle(event: string, data: any) {
    switch (event) {
      case 'chat_item_created':
      case 'chat_item_updated':
        onItem(data)
        return
      case 'client_tool_call':
        onToolCall(data)
        return
      case 'client_tool_call_canceled':
        canceledCalls.add(String(data.tool_use_id ?? ''))
        return
      case 'scoped_turn_ended':
        turn?.finish({
          outcome: data.outcome, text: data.text, refused: data.refused,
          error: data.error, error_code: data.error_code,
        })
        return
      case 'scoped_chat_ended':
        // Ended elsewhere (another window's /clear, the idle sweep): the next message opens a new one.
        // A message already on its way goes to that new chat: its turn goes on.
        if (chatId === data.chat_id) forgetChat()
        if (turn?.posted && turn.chatId === data.chat_id) turn.finish({ outcome: 'canceled' })
        return
    }
  }

  const CHAT_EVENTS = [
    'chat_item_created', 'chat_item_updated', 'client_tool_call', 'client_tool_call_canceled',
    'scoped_turn_ended', 'scoped_chat_ended',
  ]
  const unsubscribers = CHAT_EVENTS.map((event) => socket.on(event, (data: any) => {
    if (forThisChat(event, data)) handle(event, data)
  }))

  unsubscribers.push(socket.on('scoped_chat_claimed', (data: any) => {
    if (!ours(data)) return
    claimed = true
    claimError = null
    // The server's word on the tab's live chat (it may have been replaced or ended meanwhile).
    // A message on its way settles it from its own answer instead.
    const live = typeof data.chat_id === 'number' && !endedChats.has(data.chat_id) ? data.chat_id : null
    if (!posting && live !== chatId) {
      forgetChat()
      chatId = live
      // The turn's chat is gone: nothing more comes from it.
      if (turn?.posted && turn.chatId !== live) turn.finish({ outcome: 'canceled' })
    }
    settleClaim(true)
  }))
  unsubscribers.push(socket.on('scoped_chat_released', (data: any) => {
    if (!ours(data)) return
    claimed = false
    // Another window took the assistant: it stays there until the user sends from here.
    if (data.reason === 'claimed_elsewhere') wantClaim = false
  }))
  unsubscribers.push(socket.on('scoped_chat_error', (data: any) => {
    if (!ours(data)) return
    claimed = false
    claimError = "The assistant isn't available here. Try reloading."
    settleClaim(false)
  }))
  unsubscribers.push(socket.on('websocket_disconnected', () => {
    claimed = false
  }))
  // Every open of the socket (the first one included): claim the key again,
  // and check on a turn whose end may have been missed while the socket was down.
  unsubscribers.push(socket.on('websocket_reconnected', () => {
    claimed = false
    if (wantClaim) sendClaim()
    if (turn && chatId !== null) void checkTurnStillRunning(turn)
  }))
  if (socket.connected.value) sendClaim()
  // useWebSocket emits websocket_reconnected on every open, but a socket that
  // opened before this screen subscribed is caught by watching its state.
  const stopConnectedWatch = watch(socket.connected, (now, before) => {
    if (now && !before && !claimed && wantClaim) sendClaim()
  })

  async function checkTurnStillRunning(t: Turn) {
    try {
      const resp = await axios.get('/api/prompt/assistant/chat', { params: { scope_key: scopeKey() } })
      if (turn === t && !resp.data?.running) t.finish({ outcome: 'error', error: LOST_TURN })
    } catch {
      // The next reconnect checks again.
    }
  }

  // --- Ending the conversation ----------------------------------------------

  function forgetChat() {
    if (chatId !== null) endedChats.add(chatId)
    chatId = null
    items.clear()
    messages.value = []
  }

  // The last end request: a message waits for it, so it can't open its chat
  // before the end of the old one lands.
  let ending: Promise<void> = Promise.resolve()

  /** Ask the server to end the tab's chat. True once it has (or there was none to end). */
  function postEnd(): Promise<boolean> {
    const request = axios.post('/api/prompt/assistant/end', { scope_key: scopeKey() })
      .then(() => true, (e: any) => e?.response?.status === 404)
      .then((ok) => { endOwed = !ok; return ok })
    ending = ending.then(() => request.then(() => {}))
    return request
  }

  // The last end asked for didn't go through: the next message asks again
  // first, and never goes into the old conversation.
  let endOwed = false

  /** The end didn't go through: the chat (if this tab knew it) is still the tab's, so keep following it. */
  function keepChat(id: number | null) {
    if (id !== null) {
      endedChats.delete(id)
      if (chatId === null) chatId = id
    }
    error.value = NOT_ENDED
    errorCode.value = null
  }

  /** The conversation is over: its chat ends on the server, and late events are ignored.
   *  `always` asks the server even when this screen doesn't know of a chat (closing the tab).
   *  False when the server couldn't end it: the chat goes on and the error says so. */
  async function endConversation(always = false): Promise<boolean> {
    const old = chatId
    const hadChat = always || old !== null || posting
    forgetChat()
    epoch += 1
    held = []
    turn?.finish({ outcome: 'abandoned' })
    if (!hadChat) return true
    const ok = await postEnd()
    if (!ok) keepChat(old)
    return ok
  }

  /** Start over: the conversation ends. Resolves true once the server has ended it. */
  function clearHistory(): Promise<boolean> {
    pending.length = 0
    seenText = null
    error.value = null
    errorCode.value = null
    lastReply.value = ''
    return endConversation()
  }

  /** Stop the turn in flight (what was queued behind it is dropped too). */
  function stop(): void {
    pending.length = 0
    if (!turn) {
      // A send still getting ready (claiming, starting over): it sends nothing.
      if (draining) stopBeforeChat = true
      return
    }
    if (turn.posted && turn.chatId !== null) {
      stoppedChats.add(turn.chatId)
      void axios.post(`/api/chats/${turn.chatId}/stop`, {}).catch(() => {})
    } else {
      // A message still on its way: its chat is stopped as soon as the POST names it.
      stopBeforeChat = true
    }
  }

  // The screen going away lets go of the key; the conversation stays for the
  // next time the tab opens (closing the tab ends it: see ToolView).
  if (getCurrentScope()) {
    onScopeDispose(() => {
      epoch += 1
      turn?.finish({ outcome: 'abandoned' })
      stopConnectedWatch()
      unsubscribers.forEach((off) => off())
      if (claimed || wantClaim) socket.send('release_scoped_chat', keyData())
      claimed = false
      wantClaim = false
    })
  }

  // --- Sending ---------------------------------------------------------------

  async function send(text: string): Promise<void> {
    const trimmed = text.trim()
    if (!trimmed) return

    // Easter-egg slash command: start fresh (also clears any queued messages).
    if (CLEAR_COMMANDS.has(trimmed.toLowerCase())) {
      if (await clearHistory()) lastReply.value = '🧹 Fresh start — conversation cleared.'
      return
    }

    pending.push(trimmed)
    if (draining) return // a drain loop is already running; it'll pick this up

    draining = true
    running.value = true
    try {
      while (pending.length) {
        const next = pending.shift() as string
        // Not sent (and not stopped): the text and whatever was queued behind it go back to the composer.
        if ((await runOne(next)) === 'unsent') keepUnsent(next)
      }
    } finally {
      running.value = false
      draining = false
    }
  }

  /** A message that wasn't sent goes back to the panel (with anything queued behind it). */
  function keepUnsent(text: string) {
    unsent.value = [text, ...pending].join('\n')
    pending.length = 0
  }

  /** How a send went: `unsent` = it failed before the server took it, so its text comes back. */
  type SendResult = 'sent' | 'unsent' | 'stopped' | 'dropped'

  async function runOne(text: string): Promise<SendResult> {
    error.value = null
    errorCode.value = null
    lastReply.value = ''
    // A new send: an earlier Stop doesn't reach it.
    stoppedChats.clear()
    stopBeforeChat = false

    // Reset per-turn state (the host snapshots lazily via onBeforeTool).
    ctx.onRunStart?.()

    const stateForTurn = ctx.getStateContext()
    const seenBeforeTurn = seenText
    const textForTurn = coEditedText(stateForTurn)
    const screenEdits: ScreenEdit[] = seenBeforeTurn ? screenEditsSince(seenBeforeTurn, textForTurn) : []
    seenText = textForTurn

    // Emptying the prompt by hand is starting over, and the only copy of the old
    // text left is in this conversation. Asking the model not to restore it isn't
    // reliable, so the conversation ends. The message still carries the edit:
    // without it, a bare description in an empty conversation reads as a request
    // to generate.
    if (screenEdits.some(isPromptCleared) && !(await endConversation())) {
      seenText = seenBeforeTurn
      return stopBeforeChat ? 'stopped' : 'unsent'
    }

    const turnEpoch = epoch
    const claimedOk = await ensureClaimed()
    if (turnEpoch !== epoch) return 'dropped'
    if (stopBeforeChat) {
      seenText = seenBeforeTurn
      return 'stopped'
    }
    if (!claimedOk) {
      seenText = seenBeforeTurn
      error.value = claimError || NOT_CONNECTED
      return 'unsent'
    }

    await ending
    if (turnEpoch !== epoch) return 'dropped'
    if (endOwed) {
      const endedOk = await postEnd()
      if (turnEpoch !== epoch) return 'dropped'
      if (endedOk) forgetChat()
      if (stopBeforeChat) {
        seenText = seenBeforeTurn
        return 'stopped'
      }
      if (!endedOk) {
        seenText = seenBeforeTurn
        error.value = NOT_ENDED
        errorCode.value = null
        return 'unsent'
      }
    }
    // Stop can also land while an end that was already on its way settles.
    if (stopBeforeChat) {
      seenText = seenBeforeTurn
      return 'stopped'
    }

    const current: Turn = { chatId, posted: false, toolsRun: 0, finish: () => {} }
    const ended = new Promise<TurnEnd>((resolve) => {
      current.finish = (end) => {
        if (turn === current) turn = null
        resolve(end)
      }
    })
    turn = current

    const body = {
      scope_key: scopeKey(),
      project_id: ctx.getProjectId?.() ?? null,
      text,
      state_context: stateForTurn,
      screen_edits: screenEdits,
    }
    posting = true
    let resp: any
    try {
      try {
        resp = await axios.post('/api/prompt/assistant/messages', body)
      } catch (e: any) {
        // The server lost this screen's claim (a reconnect raced it): claim again, once.
        if (e?.response?.status !== 409 || e?.response?.data?.detail?.code !== 'no_owner') throw e
        claimed = false
        if (!(await ensureClaimed())) throw e
        resp = await axios.post('/api/prompt/assistant/messages', body)
      }
    } catch (e: any) {
      posting = false
      held = []
      const stopped = stopBeforeChat
      stopBeforeChat = false
      current.finish({ outcome: 'abandoned' })
      if (turnEpoch !== epoch) return 'dropped'
      seenText = seenBeforeTurn
      if (stopped) return 'stopped'
      const { message, code } = errorDetail(e)
      error.value = message
      errorCode.value = code
      return 'unsent'
    } finally {
      posting = false
    }

    const sentTo = resp.data?.chat_id as number
    if (turnEpoch !== epoch) {
      // Started over while this was on its way: the chat it opened is over too.
      endedChats.add(sentTo)
      held = []
      if (!(await postEnd())) keepChat(sentTo)
      return 'dropped'
    }
    if (goneChats.has(sentTo)) {
      // The chat ended while the message was on its way: nothing will come of it.
      held = []
      stopBeforeChat = false
      endedChats.add(sentTo)
      if (chatId === sentTo) forgetChat()
      current.finish({ outcome: 'abandoned' })
      seenText = seenBeforeTurn
      const stopped = stopBeforeChat
      stopBeforeChat = false
      error.value = stopped ? null : NOT_SENT
      return stopped ? 'stopped' : 'unsent'
    }
    // The answer names the tab's chat: a different one means the old one was replaced.
    if (chatId !== null && chatId !== sentTo) forgetChat()
    endedChats.delete(sentTo)
    chatId = sentTo
    current.chatId = sentTo
    current.posted = true
    const replay = held
    held = []
    if (stopBeforeChat) {
      // Stopped while the message was on its way: stop the chat before anything it sent runs.
      stoppedChats.add(sentTo)
      stopBeforeChat = false
      await axios.post(`/api/chats/${sentTo}/stop`, {}).catch(() => {})
    }
    for (const { event, data } of replay) {
      if (data.chat_id === sentTo) handle(event, data)
    }

    const end = await ended
    // Let tool calls that arrived before the end finish their bookkeeping.
    await toolChain
    if (turnEpoch !== epoch || end.outcome === 'abandoned') return 'sent'
    if (end.outcome === 'completed') {
      if (end.refused) {
        error.value = end.text || 'The assistant declined this request.'
        return 'sent'
      }
      lastReply.value = end.text || ''
      return 'sent'
    }
    if (end.outcome === 'canceled') {
      pending.length = 0
      if (end.error) error.value = end.error
      if (end.error_code === 'owner_gone') claimed = false
      return 'sent'
    }
    // A failed turn that changed nothing on screen didn't read the hand edits
    // either: report them again with the next message.
    if (current.toolsRun === 0) seenText = seenBeforeTurn
    if (end.error_code === 'no_owner') claimed = false
    pending.length = 0
    error.value = end.error || 'Something went wrong. Try again.'
    errorCode.value = end.error_code || null
    return 'sent'
  }

  return { messages, running, error, errorCode, lastReply, unsent, send, stop, clearHistory, endConversation }
}
