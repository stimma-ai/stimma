import assert from 'node:assert/strict'
import test from 'node:test'
import axios from 'axios'
import { effectScope, ref } from 'vue'
import { usePromptMiniAgent } from './usePromptMiniAgent.ts'

const KEY = 'flux_dev__i_tab1'
const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0))
async function settle(times = 5) {
  for (let i = 0; i < times; i++) await tick()
}

/** The app's WebSocket as the composable sees it: records sends, delivers events. */
function fakeSocket({ autoClaim = true, chatId = null as number | null } = {}) {
  const handlers = new Map<string, Set<(data: any) => void>>()
  const sent: { event: string; data: any }[] = []
  const socket = {
    connected: ref(true),
    sent,
    on(event: string, handler: (data: any) => void) {
      if (!handlers.has(event)) handlers.set(event, new Set())
      handlers.get(event)!.add(handler)
      return () => handlers.get(event)!.delete(handler)
    },
    send(event: string, data: any) {
      if (!socket.connected.value) return false
      sent.push({ event, data })
      if (autoClaim && event === 'claim_scoped_chat') {
        queueMicrotask(() => socket.emit('scoped_chat_claimed', { ...data, chat_id: chatId }))
      }
      return true
    },
    emit(event: string, data: any) {
      for (const handler of [...(handlers.get(event) ?? [])]) handler(data)
    },
    listeners(event: string) {
      return handlers.get(event)?.size ?? 0
    },
  }
  return socket
}

/** Records HTTP calls; each message opens (or continues) chat `nextChat`. */
function fakeServer() {
  const posts: { url: string; body: any }[] = []
  const state = {
    nextChat: 7,
    failNext: null as any,
    // Holds the next message POST until called.
    gate: null as Promise<void> | null,
    endFails: false,
    // Holds the next stop POST until called.
    stopGate: null as Promise<void> | null,
  }
  const realPost = axios.post
  const realGet = axios.get
  ;(axios as any).post = async (url: string, body: any) => {
    posts.push({ url, body })
    if (url.endsWith('/assistant/messages')) {
      if (state.gate) {
        const gate = state.gate
        state.gate = null
        await gate
      }
      if (state.failNext) {
        const failure = state.failNext
        state.failNext = null
        throw failure
      }
      return { data: { chat_id: state.nextChat, item_id: posts.length } }
    }
    if (url.endsWith('/assistant/end')) {
      // The server couldn't end the chat (its turn didn't stop).
      if (state.endFails) {
        throw Object.assign(new Error('Request failed with status code 409'), {
          response: { status: 409, data: { detail: { code: 'still_running' } } },
        })
      }
      return { data: { ended: true } }
    }
    if (url.endsWith('/stop') && state.stopGate) {
      const gate = state.stopGate
      state.stopGate = null
      await gate
    }
    return { data: { accepted: true } }
  }
  ;(axios as any).get = async () => ({ data: { chat_id: state.nextChat, running: false } })
  return {
    posts,
    state,
    urls: () => posts.map((p) => p.url),
    restore: () => { (axios as any).post = realPost; (axios as any).get = realGet },
  }
}

function editor(prompt = 'a dog') {
  const screen = { prompt, batch: 1 }
  const ran: { name: string; args: any }[] = []
  const blockers = new Map<string, Promise<void>>()
  let snapshots = 0
  let snapshotTaken = false
  const NON_MUTATING = new Set(['read_editor', 'search_loras', 'set_batch_size'])
  const context = {
    getStateContext: () => ({ prompt: screen.prompt, batch_size: screen.batch }),
    runTool: async (name: string, args: any) => {
      await blockers.get(name)
      ran.push({ name, args })
      if (name === 'set_prompt') screen.prompt = args.text
      if (name === 'set_batch_size') screen.batch = args.size
      if (name === 'explode') throw new Error('That control is gone.')
      return `${name} done`
    },
    onRunStart: () => { snapshotTaken = false },
    onBeforeTool: (name: string) => {
      if (!snapshotTaken && !NON_MUTATING.has(name)) {
        snapshots += 1
        snapshotTaken = true
      }
    },
    getProjectId: () => null,
    getScopeKey: () => KEY,
    getProfileId: () => 'p1',
  }
  return { screen, ran, blockers, context, snapshots: () => snapshots }
}

function setup(options: { chatId?: number | null; prompt?: string; socketDown?: boolean } = {}) {
  const server = fakeServer()
  const socket = fakeSocket({ chatId: options.chatId ?? null })
  if (options.socketDown) socket.connected.value = false
  const ed = editor(options.prompt)
  const scope = effectScope()
  const agent = scope.run(() => usePromptMiniAgent({ ...ed.context, socket, claimTimeoutMs: 200 }))!
  return { server, socket, ed, scope, agent }
}

const call = (chat: number, id: string, name: string, args: object = {}) =>
  ({ chat_id: chat, tool_use_id: id, name, arguments: args, profile_id: 'p1' })
const ended = (chat: number, extra: object = {}) => ({
  chat_id: chat, kind: 'tool_screen', scope_key: KEY, outcome: 'completed', text: 'Done.', refused: false,
  tool_calls: 0, error: null, error_code: null, ...extra,
})

test('claims the tab on mount and lets go when the screen goes away', async () => {
  const { server, socket, scope } = setup()
  try {
    assert.deepEqual(socket.sent[0], { event: 'claim_scoped_chat', data: { kind: 'tool_screen', scope_key: KEY, profile_id: 'p1' } })
    scope.stop()
    assert.equal(socket.sent.at(-1)!.event, 'release_scoped_chat')
    assert.equal(socket.listeners('client_tool_call'), 0)
    // Going away doesn't end the conversation: the tab picks it up again later.
    assert.ok(!server.urls().some((u) => u.endsWith('/assistant/end')))
  } finally {
    server.restore()
  }
})

test('a turn runs its tools in order, snapshots once, and shows the reply', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const sending = agent.send('a fox in snow, watercolor, two of them')
    await settle()
    assert.equal(agent.running.value, true)
    const message = server.posts.find((p) => p.url.endsWith('/assistant/messages'))!
    assert.equal(message.body.scope_key, KEY)
    assert.equal(message.body.text, 'a fox in snow, watercolor, two of them')
    assert.deepEqual(message.body.state_context, { prompt: 'a dog', batch_size: 1 })
    assert.deepEqual(message.body.screen_edits, [])

    socket.emit('agent_started', { chat_id: 7 })
    socket.emit('client_tool_call', call(7, 'c1', 'read_editor'))
    socket.emit('client_tool_call', call(7, 'c2', 'set_prompt', { text: 'a fox in snow, watercolor' }))
    socket.emit('client_tool_call', call(7, 'c3', 'set_batch_size', { size: 2 }))
    socket.emit('client_tool_call', call(7, 'c4', 'set_prompt', { text: 'a red fox in snow, watercolor' }))
    await settle()
    socket.emit('scoped_turn_ended', ended(7, { text: 'Made it a watercolor fox, two at a time.', tool_calls: 4 }))
    await sending

    assert.deepEqual(ed.ran.map((r) => r.name), ['read_editor', 'set_prompt', 'set_batch_size', 'set_prompt'])
    assert.equal(ed.screen.prompt, 'a red fox in snow, watercolor')
    assert.equal(ed.screen.batch, 2)
    assert.equal(ed.snapshots(), 1)
    const results = server.posts.filter((p) => p.url === '/api/chats/7/client-tool-result')
    assert.deepEqual(results.map((r) => r.body.tool_use_id), ['c1', 'c2', 'c3', 'c4'])
    assert.ok(results.every((r) => r.body.is_error === false))
    assert.equal(agent.lastReply.value, 'Made it a watercolor fox, two at a time.')
    assert.equal(agent.running.value, false)

    // The next message continues the same chat and takes its own undo snapshot.
    const second = agent.send('make it a lynx')
    await settle()
    socket.emit('client_tool_call', call(7, 'c5', 'set_prompt', { text: 'a lynx' }))
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await second
    assert.equal(ed.snapshots(), 2)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a tool that throws answers with an error', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const sending = agent.send('do it')
    await settle()
    socket.emit('client_tool_call', call(7, 'c1', 'explode'))
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await sending
    const result = server.posts.find((p) => p.url === '/api/chats/7/client-tool-result')!
    assert.deepEqual(result.body, { tool_use_id: 'c1', result: 'That control is gone.', is_error: true })
    scope.stop()
  } finally {
    server.restore()
  }
})

test('messages typed during a turn go one at a time, after it ends', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('one')
    await settle()
    void agent.send('two')
    void agent.send('three')
    await settle()
    const sent = () => server.posts.filter((p) => p.url.endsWith('/assistant/messages')).map((p) => p.body.text)
    assert.deepEqual(sent(), ['one'])
    socket.emit('scoped_turn_ended', ended(7))
    await settle()
    assert.deepEqual(sent(), ['one', 'two'])
    socket.emit('scoped_turn_ended', ended(7))
    await settle()
    assert.deepEqual(sent(), ['one', 'two', 'three'])
    socket.emit('scoped_turn_ended', ended(7))
    await first
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('/clear mid-turn ends the chat; its late events do nothing and the next message opens a new one', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const sending = agent.send('make it a fox')
    await settle()
    await agent.send('/clear')
    await sending
    assert.deepEqual(server.posts.filter((p) => p.url.endsWith('/assistant/end')).map((p) => p.body), [{ scope_key: KEY }])
    assert.equal(agent.running.value, false)

    // The old chat's call and end arrive late: nothing runs, nothing shows.
    socket.emit('client_tool_call', call(7, 'late', 'set_prompt', { text: 'stale edit' }))
    socket.emit('scoped_turn_ended', ended(7, { text: 'stale reply' }))
    await settle()
    assert.equal(ed.screen.prompt, 'a dog')
    assert.notEqual(agent.lastReply.value, 'stale reply')

    server.state.nextChat = 8
    const next = agent.send('make it a cat')
    await settle()
    socket.emit('client_tool_call', call(8, 'n1', 'set_prompt', { text: 'a cat' }))
    await settle()
    socket.emit('scoped_turn_ended', ended(8, { text: 'A cat.' }))
    await next
    assert.equal(ed.screen.prompt, 'a cat')
    assert.equal(agent.lastReply.value, 'A cat.')
    scope.stop()
  } finally {
    server.restore()
  }
})

test('nothing to end before anything was sent', async () => {
  const { server, scope, agent } = setup()
  try {
    await agent.send('/clear')
    assert.deepEqual(server.posts, [])
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a chat reopened from an earlier visit ends on /clear', async () => {
  const { server, scope, agent } = setup({ chatId: 5 })
  try {
    await settle()
    await agent.send('/clear')
    assert.deepEqual(server.urls(), ['/api/prompt/assistant/end'])
    scope.stop()
  } finally {
    server.restore()
  }
})

test('emptying the prompt by hand ends the chat before the message that reports it', async () => {
  const { server, socket, ed, scope, agent } = setup({ prompt: 'a fox in a snowy forest at dawn' })
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first

    ed.screen.prompt = ''
    server.state.nextChat = 9
    const second = agent.send('a lynx on a rock')
    await settle()
    const urls = server.urls()
    const endAt = urls.lastIndexOf('/api/prompt/assistant/end')
    const messageAt = urls.lastIndexOf('/api/prompt/assistant/messages')
    assert.ok(endAt >= 0 && endAt < messageAt, 'end goes out before the message')
    const body = server.posts[messageAt].body
    assert.deepEqual(body.screen_edits, [{ field: 'prompt', before: 'a fox in a snowy forest at dawn', after: '' }])
    // The cleared text reaches the model only as that edit's "before", in a chat that starts fresh.
    socket.emit('scoped_turn_ended', ended(9))
    await second
    scope.stop()
  } finally {
    server.restore()
  }
})

test('events of other chats are ignored', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const sending = agent.send('go')
    await settle()
    socket.emit('client_tool_call', call(99, 'x', 'set_prompt', { text: 'someone else' }))
    socket.emit('scoped_turn_ended', { ...ended(99), scope_key: 'another_tab' })
    socket.emit('chat_item_created', { chat_id: 99, item: { id: 1, item_type: 'assistant_message', message_text: 'not ours' } })
    await settle()
    assert.equal(ed.screen.prompt, 'a dog')
    assert.equal(agent.running.value, true)
    assert.deepEqual(agent.messages.value, [])
    socket.emit('chat_item_created', { chat_id: 7, item: { id: 2, item_type: 'user_message', message_text: 'go' } })
    socket.emit('scoped_turn_ended', ended(7))
    await sending
    assert.deepEqual(agent.messages.value, [{ role: 'user', content: 'go' }])
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a first turn that starts before its message is answered still runs', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    let release!: () => void
    const realPost = axios.post
    ;(axios as any).post = async (url: string, body: any) => {
      if (url.endsWith('/assistant/messages')) await new Promise<void>((resolve) => { release = resolve })
      return realPost(url, body)
    }
    const sending = agent.send('go')
    await settle()
    socket.emit('agent_started', { chat_id: 7 })
    socket.emit('client_tool_call', call(7, 'c1', 'set_prompt', { text: 'early' }))
    await settle()
    assert.equal(ed.screen.prompt, 'a dog', 'held until the chat is known')
    release()
    await settle()
    assert.equal(ed.screen.prompt, 'early')
    socket.emit('scoped_turn_ended', ended(7))
    await sending
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a canceled call is dropped', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const sending = agent.send('go')
    await settle()
    let release!: () => void
    const blocked = new Promise<void>((resolve) => { release = resolve })
    ed.blockers.set('search_loras', blocked)
    socket.emit('client_tool_call', call(7, 'slow', 'search_loras', { query: 'fox' }))
    socket.emit('client_tool_call', call(7, 'c2', 'set_prompt', { text: 'never' }))
    socket.emit('client_tool_call_canceled', { chat_id: 7, tool_use_id: 'c2', profile_id: 'p1' })
    release()
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await sending
    assert.equal(ed.screen.prompt, 'a dog')
    assert.deepEqual(server.posts.filter((p) => p.url.includes('client-tool-result')).map((p) => p.body.tool_use_id), ['slow'])
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a turn error shows its message and code; a refusal shows as declining', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('go')
    await settle()
    socket.emit('scoped_turn_ended', ended(7, { outcome: 'error', text: '', error: 'Add credits to keep going.', error_code: 'subscription_required' }))
    await first
    assert.equal(agent.error.value, 'Add credits to keep going.')
    assert.equal(agent.errorCode.value, 'subscription_required')

    const second = agent.send('do something bad')
    await settle()
    assert.equal(agent.error.value, null)
    socket.emit('scoped_turn_ended', ended(7, { text: "I can't help with that.", refused: true }))
    await second
    assert.equal(agent.error.value, "I can't help with that.")
    scope.stop()
  } finally {
    server.restore()
  }
})

test('another window taking the assistant: this one claims it back when the user sends here', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    await settle()
    socket.emit('scoped_chat_released', { kind: 'tool_screen', scope_key: KEY, profile_id: 'p1', reason: 'claimed_elsewhere' })
    // A reconnect doesn't take it back on its own.
    const claims = () => socket.sent.filter((s) => s.event === 'claim_scoped_chat').length
    const before = claims()
    socket.emit('websocket_reconnected', { generation: 2 })
    assert.equal(claims(), before)
    const sending = agent.send('go')
    await settle()
    assert.equal(claims(), before + 1)
    socket.emit('scoped_turn_ended', ended(7))
    await sending
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a reconnect claims again', async () => {
  const { server, socket, scope } = setup()
  try {
    await settle()
    const claims = () => socket.sent.filter((s) => s.event === 'claim_scoped_chat').length
    socket.emit('websocket_disconnected', {})
    socket.emit('websocket_reconnected', { generation: 2 })
    assert.equal(claims(), 2)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('stop asks the server to stop the turn and drops what was queued', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const sending = agent.send('one')
    await settle()
    void agent.send('two')
    agent.stop()
    await settle()
    assert.ok(server.urls().includes('/api/chats/7/stop'))
    socket.emit('scoped_turn_ended', ended(7, { outcome: 'canceled', text: '' }))
    await sending
    assert.deepEqual(server.posts.filter((p) => p.url.endsWith('/assistant/messages')).map((p) => p.body.text), ['one'])
    assert.equal(agent.error.value, null)
    scope.stop()
  } finally {
    server.restore()
  }
})

/** Holds the next message POST; returns its release. */
function holdNextMessage(server: ReturnType<typeof fakeServer>) {
  let release!: () => void
  server.state.gate = new Promise<void>((resolve) => { release = resolve })
  return () => release()
}

test("a replaced chat's early events are kept and replayed once the message names it", async () => {
  // The tab knew chat 5 (e.g. from yesterday); it was swept, so this message opens chat 7.
  const { server, socket, ed, scope, agent } = setup({ chatId: 5 })
  try {
    await settle()
    const release = holdNextMessage(server)
    const sending = agent.send('a fox in snow')
    await settle()
    socket.emit('scoped_chat_ended', { chat_id: 5, kind: 'tool_screen', scope_key: KEY, profile_id: 'p1' })
    socket.emit('chat_item_created', { chat_id: 7, item: { id: 11, item_type: 'user_message', message_text: 'a fox in snow' } })
    socket.emit('client_tool_call', call(7, 'c1', 'set_prompt', { text: 'a fox in snow' }))
    socket.emit('scoped_turn_ended', ended(7, { text: 'Wrote it.' }))
    await settle()
    assert.equal(ed.screen.prompt, 'a dog', 'held until the message names its chat')
    release()
    await sending
    assert.equal(ed.screen.prompt, 'a fox in snow')
    assert.deepEqual(server.posts.filter((p) => p.url.includes('client-tool-result')).map((p) => p.url), ['/api/chats/7/client-tool-result'])
    assert.equal(agent.lastReply.value, 'Wrote it.')
    assert.deepEqual(agent.messages.value, [{ role: 'user', content: 'a fox in snow' }])
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a claim naming a different chat follows it', async () => {
  const { server, socket, ed, scope, agent } = setup({ chatId: 5 })
  try {
    await settle()
    // Another device ended chat 5 and opened chat 9 while this one was away.
    socket.emit('scoped_chat_claimed', { kind: 'tool_screen', scope_key: KEY, chat_id: 9, profile_id: 'p1' })
    server.state.nextChat = 9
    const sending = agent.send('go')
    await settle()
    socket.emit('client_tool_call', call(9, 'c1', 'set_prompt', { text: 'nine' }))
    await settle()
    socket.emit('scoped_turn_ended', ended(9))
    await sending
    assert.equal(ed.screen.prompt, 'nine')
    scope.stop()
  } finally {
    server.restore()
  }
})

test('Stop during the first message stops its chat before anything runs', async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const release = holdNextMessage(server)
    const sending = agent.send('a fox in snow')
    await settle()
    agent.stop()
    socket.emit('client_tool_call', call(7, 'c1', 'set_prompt', { text: 'should not run' }))
    await settle()
    release()
    await settle()
    socket.emit('client_tool_call', call(7, 'c2', 'set_batch_size', { size: 4 }))
    await settle()
    socket.emit('scoped_turn_ended', ended(7, { outcome: 'canceled', text: '' }))
    await sending
    assert.deepEqual(ed.ran, [])
    const urls = server.urls()
    assert.ok(urls.includes('/api/chats/7/stop'))
    // The stopped calls aren't run; they're answered as not done.
    assert.ok(server.posts.filter((p) => p.url.includes('client-tool-result')).every((p) => p.body.is_error))
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('after a failed end the next message asks again and never reaches the old chat', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first

    server.state.endFails = true
    await agent.send('/clear')
    await settle()
    assert.equal(agent.error.value, "Couldn't start over. Try again.")
    assert.equal(agent.lastReply.value, '', "a start-over that didn't happen isn't announced")

    // Still failing: the message isn't sent anywhere, and its text comes back.
    await agent.send('make it a cat')
    const sentTexts = () => server.posts.filter((p) => p.url.endsWith('/assistant/messages')).map((p) => p.body.text)
    assert.deepEqual(sentTexts(), ['hello'])
    assert.equal(agent.error.value, "Couldn't start over. Try again.")
    assert.equal(agent.unsent.value, 'make it a cat')
    assert.equal(agent.running.value, false)

    // The end goes through on the retry: the message opens a new chat.
    server.state.endFails = false
    server.state.nextChat = 8
    const ends = () => server.urls().filter((u) => u.endsWith('/assistant/end')).length
    const endsBefore = ends()
    const next = agent.send('make it a cat')
    await settle()
    assert.equal(ends(), endsBefore + 1)
    assert.deepEqual(sentTexts(), ['hello', 'make it a cat'])
    socket.emit('scoped_turn_ended', ended(7, { text: 'old chat' }))
    socket.emit('scoped_turn_ended', ended(8, { text: 'A cat.' }))
    await next
    assert.equal(agent.lastReply.value, 'A cat.')
    assert.equal(agent.error.value, null)
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a failed end before an emptied-prompt message holds the message back', async () => {
  const { server, socket, ed, scope, agent } = setup({ prompt: 'a fox at dawn' })
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first

    ed.screen.prompt = ''
    server.state.endFails = true
    await agent.send('an owl')
    const messages = server.posts.filter((p) => p.url.endsWith('/assistant/messages'))
    assert.equal(messages.length, 1, 'the old conversation never gets this message')
    assert.equal(agent.error.value, "Couldn't start over. Try again.")
    assert.equal(agent.unsent.value, 'an owl')
    scope.stop()
  } finally {
    server.restore()
  }
})

test('/clear says the conversation was cleared once the server has ended it', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first
    let release!: () => void
    const realPost = axios.post
    ;(axios as any).post = async (url: string, body: any) => {
      if (url.endsWith('/assistant/end')) await new Promise<void>((resolve) => { release = resolve })
      return realPost(url, body)
    }
    const clearing = agent.send('/clear')
    await settle()
    assert.equal(agent.lastReply.value, '', 'not before the end lands')
    release()
    await clearing
    assert.match(agent.lastReply.value, /conversation cleared/)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('a message answered with a chat that ended on the way fails instead of waiting forever', async () => {
  const { server, socket, ed, scope, agent } = setup({ chatId: 5 })
  try {
    await settle()
    server.state.nextChat = 5
    const release = holdNextMessage(server)
    const sending = agent.send('a fox in snow')
    await settle()
    socket.emit('scoped_chat_ended', { chat_id: 5, kind: 'tool_screen', scope_key: KEY, profile_id: 'p1' })
    release()
    await sending
    assert.equal(agent.running.value, false)
    assert.equal(agent.error.value, "Couldn't send that. Try again.")
    // Whatever that chat still sends does nothing.
    socket.emit('client_tool_call', call(5, 'late', 'set_prompt', { text: 'late' }))
    await settle()
    assert.equal(ed.screen.prompt, 'a dog')
    scope.stop()
  } finally {
    server.restore()
  }
})

test("Stop holds even when the turn's end lands before the stop request answers", async () => {
  const { server, socket, ed, scope, agent } = setup()
  try {
    const releaseMessage = holdNextMessage(server)
    let releaseStop!: () => void
    server.state.stopGate = new Promise<void>((resolve) => { releaseStop = resolve })
    const sending = agent.send('a fox in snow')
    await settle()
    agent.stop()
    socket.emit('client_tool_call', call(7, 'c1', 'set_prompt', { text: 'should not run' }))
    await settle()
    releaseMessage()
    await settle()
    assert.ok(server.urls().includes('/api/chats/7/stop'), 'the stop request is out')
    socket.emit('scoped_turn_ended', ended(7, { outcome: 'canceled', text: '' }))
    await settle()
    releaseStop()
    await sending
    await settle()
    assert.deepEqual(ed.ran, [])
    assert.equal(ed.screen.prompt, 'a dog')
    const answered = server.posts.filter((p) => p.url.includes('client-tool-result'))
    assert.deepEqual(answered.map((p) => [p.body.tool_use_id, p.body.is_error]), [['c1', true]])
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test("a send that can't reach the server gives its text back, with what was queued behind it", async () => {
  const { server, scope, agent } = setup({ socketDown: true })
  try {
    const first = agent.send('a fox in snow')
    void agent.send('make it a watercolor')
    await first
    await settle()
    assert.equal(agent.error.value, "Can't reach Stimma right now. Try again in a moment.")
    assert.equal(agent.unsent.value, 'a fox in snow\nmake it a watercolor')
    assert.ok(!server.urls().some((u) => u.endsWith('/assistant/messages')))
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('Stop while the start-over is retried sends nothing and keeps the text out', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first
    server.state.endFails = true
    await agent.send('/clear')
    server.state.endFails = false

    let release!: () => void
    const realPost = axios.post
    ;(axios as any).post = async (url: string, body: any) => {
      if (url.endsWith('/assistant/end')) await new Promise<void>((resolve) => { release = resolve })
      return realPost(url, body)
    }
    const sending = agent.send('make it a cat')
    await settle()
    assert.equal(agent.running.value, true)
    agent.stop()
    release()
    await sending
    assert.deepEqual(server.posts.filter((p) => p.url.endsWith('/assistant/messages')).map((p) => p.body.text), ['hello'])
    assert.equal(agent.unsent.value, '')
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})

test('Stop while a start-over is still on its way sends nothing', async () => {
  const { server, socket, scope, agent } = setup()
  try {
    const first = agent.send('hello')
    await settle()
    socket.emit('scoped_turn_ended', ended(7))
    await first

    let release!: () => void
    const realPost = axios.post
    ;(axios as any).post = async (url: string, body: any) => {
      if (url.endsWith('/assistant/end')) await new Promise<void>((resolve) => { release = resolve })
      return realPost(url, body)
    }
    const clearing = agent.send('/clear')
    await settle()
    const sending = agent.send('make it a cat')
    await settle()
    agent.stop()
    release()
    await clearing
    await sending
    await settle()
    assert.deepEqual(server.posts.filter((p) => p.url.endsWith('/assistant/messages')).map((p) => p.body.text), ['hello'])
    assert.equal(agent.unsent.value, '')
    assert.equal(agent.running.value, false)
    scope.stop()
  } finally {
    server.restore()
  }
})
