import assert from 'node:assert/strict'
import test from 'node:test'
import axios from 'axios'
import { effectScope } from 'vue'

// The app's config reads browser storage when it loads.
const stored = new Map<string, string>()
;(globalThis as any).localStorage ??= {
  getItem: (k: string) => stored.get(k) ?? null,
  setItem: (k: string, v: string) => { stored.set(k, String(v)) },
  removeItem: (k: string) => { stored.delete(k) },
  key: (i: number) => [...stored.keys()][i] ?? null,
  get length() { return stored.size },
}
const { usePromptMiniAgent } = await import('./usePromptMiniAgent.ts')

/** Records posts; every step replies with a short message and no tool calls. */
function recordPosts() {
  const posts: { url: string; body: any }[] = []
  const real = axios.post
  ;(axios as any).post = async (url: string, body: any) => {
    posts.push({ url, body })
    return { data: url.endsWith('/agent/step') ? { message: 'Done.', tool_calls: [] } : { ended: true } }
  }
  return { posts, restore: () => { (axios as any).post = real } }
}

const context = { getStateContext: () => ({ prompt: 'a dog' }), runTool: () => 'ok' }

test('/clear ends the conversation the server holds, then starts a new one', async () => {
  const { posts, restore } = recordPosts()
  try {
    const agent = usePromptMiniAgent(context)
    await agent.send('make it a fox')
    const first = posts.find((p) => p.url.endsWith('/agent/step'))!.body.session_id
    await agent.send('/clear')
    assert.deepEqual(posts.filter((p) => p.url.endsWith('/agent/end')).map((p) => p.body), [{ session_id: first }])
    await agent.send('make it a cat')
    const second = posts.filter((p) => p.url.endsWith('/agent/step')).at(-1)!.body.session_id
    assert.notEqual(second, first)
  } finally {
    restore()
  }
})

test('nothing to end before a step went out', async () => {
  const { posts, restore } = recordPosts()
  try {
    const agent = usePromptMiniAgent(context)
    await agent.send('/clear')
    assert.deepEqual(posts, [])
  } finally {
    restore()
  }
})

test('the screen going away ends the conversation', async () => {
  const { posts, restore } = recordPosts()
  try {
    const scope = effectScope()
    const agent = scope.run(() => usePromptMiniAgent(context))!
    await agent.send('make it a fox')
    const id = posts[0].body.session_id
    scope.stop()
    assert.deepEqual(posts.filter((p) => p.url.endsWith('/agent/end')).map((p) => p.body), [{ session_id: id }])
  } finally {
    restore()
  }
})
