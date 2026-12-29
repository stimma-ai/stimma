// The frame feed keeps asking until every frame is in, whatever the editor
// does meanwhile, and loads again a frame it let go of.
import test from 'node:test'
import assert from 'node:assert/strict'
import { FrameFeed, MAX_IMAGES, type FeedIo } from './frameFeed.ts'

const doc = (token: string, keys: string[]) => ({
  width: 100, height: 100, fps: 24, background: '#000', duration: 1, params: [], slots: {}, orphans: [], frames_token: token,
  tracks: [{ id: 'text', kind: 'text', items: [{ id: 't', kind: 'text', track: 'text', start: 0, duration: 1, text: 'x',
    frames: { rect: { x: 0, y: 0, w: 10, h: 10 }, full: keys, low: null, at: keys.map((_, i) => i / 24), low_scale: null } }] }],
}) as any

const tick = (ms = 0) => new Promise(r => setTimeout(r, ms))

test('an edit while a status call is out does not stop the feed', async t => {
  const calls: string[] = []
  let release: (() => void) | null = null
  const io: FeedIo = {
    async status(token, _t, since) {
      calls.push(token)
      if (token === 'a') await new Promise<void>(r => { release = r })
      return { known: true, ready: token === 'b' ? ['k2'].slice(since) : [], next: token === 'b' ? 1 : 0, total: 1, failed: [] }
    },
    async load() { return {} as HTMLImageElement },
  }
  const feed = new FrameFeed(() => 0, () => {}, io)
  t.after(() => { feed.dispose(); release?.() })
  feed.setTimeline(doc('a', ['k1']))
  await tick(5)
  assert.deepEqual(calls, ['a'])
  feed.setTimeline(doc('b', ['k2']))  // the poll it asks for finds the feed busy
  await tick(5)
  release!()
  await tick(20)
  assert.ok(calls.includes('b'), `asked about: ${calls.join()}`)
  await tick(5)
  assert.ok(feed.image('k2'))
  feed.dispose()
})

test('a frame let go of is loaded again when asked for', async t => {
  const keys = Array.from({ length: MAX_IMAGES + 5 }, (_, i) => `k${i}`)
  let loads = 0
  const io: FeedIo = {
    async status(_token, _t, since) { return { known: true, ready: keys.slice(since), next: keys.length, total: keys.length, failed: [] } },
    async load() { loads++; return {} as HTMLImageElement },
  }
  const feed = new FrameFeed(() => 0, () => {}, io)
  t.after(() => feed.dispose())
  feed.setTimeline(doc('a', keys))
  await tick(30)
  const before = loads
  assert.equal(feed.image('k0'), null)  // the oldest went to keep memory in bounds
  await tick(5)
  assert.equal(loads, before + 1)
  assert.ok(feed.image('k0'))
  assert.equal(feed.progress.t, undefined)  // all were in once: no bar comes back
  feed.dispose()
})
