import assert from 'node:assert/strict'
import test from 'node:test'
import { SegmentedLoopPlayback, startupRendition } from './segmentedLoopPlayback.js'

const owner = { video: {}, urls: { playback: 'https://example.test/movie' } }
const manifest = {
  renditions: [{ id: 'small', bandwidth: 1200000 }, { id: 'large', bandwidth: 9000000 }],
  segment_duration: 2, duration: 18, segment_count: 9,
}

test('a transfer timeout expires and fast segments recover playback and prefetch', async t => {
  globalThis.window = { location: { href: owner.urls.playback } }
  t.after(() => { delete globalThis.window })
  let now = 1
  t.mock.method(performance, 'now', () => now)
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const fetch = t.mock.method(globalThis, 'fetch', async (_, { signal }) => ({
    ok: true,
    arrayBuffer: () => new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('aborted')))),
  }))
  const first = new SegmentedLoopPlayback(owner, manifest)
  async function timeout() {
    const part = first.fetchPart(first.chooseVariant(), 'segment-0.m4s', 0)
    await Promise.resolve()
    t.mock.timers.tick(2000)
    await assert.rejects(part, /timed out/)
  }
  await timeout()
  assert.equal(startupRendition(manifest).id, 'small')
  const short = { ...manifest, segment_count: 1, duration: 2 }
  const cached = new SegmentedLoopPlayback(owner, short)
  now += 31000
  assert.equal(startupRendition(manifest).id, 'large')
  await timeout()
  const fast = new SegmentedLoopPlayback(owner, short)
  fetch.mock.mockImplementation(async () => ({
    ok: true, arrayBuffer: async () => { now += 10; return new ArrayBuffer(240000) },
  }))
  await fast.fetchPart(fast.chooseVariant(), 'segment-0.m4s', 0)
  assert.equal(fast.chooseVariant().id, 'large')
  assert.equal(startupRendition(manifest).id, 'small')
  const recovered = new SegmentedLoopPlayback(owner, manifest)
  for (let i = 0; i < 3; i++) {
    await recovered.fetchPart(recovered.chooseVariant(), `segment-${i}.m4s`, 0)
  }
  assert.equal(startupRendition(manifest).id, 'large')
  assert.equal(new SegmentedLoopPlayback(owner, manifest).chooseVariant().id, 'large')

  // Transfers can keep up without meeting the conservative ABR margin.
  const active = new SegmentedLoopPlayback(owner, manifest)
  active.degrade()
  fetch.mock.mockImplementation(async () => ({
    ok: true, arrayBuffer: async () => { now += 1000; return new ArrayBuffer(1000000) },
  }))
  for (let i = 0; i < 30; i++) {
    assert.equal(active.chooseVariant().id, 'small')
    await active.fetchPart(active.chooseVariant(), `segment-${i}.m4s`, 0)
  }
  assert.equal(active.chooseVariant().id, 'large')

  // A cached fallback also needs a probe when no new measurements arrive.
  fetch.mock.mockImplementation(async () => ({
    ok: true, arrayBuffer: async () => { now += 1000; return new ArrayBuffer(240000) },
  }))
  cached.degrade()
  for (let i = 0; i < 12; i++) await cached.fetchPart(cached.chooseVariant(), 'segment-0.m4s', 0)
  assert.equal(cached.samples, 1)
  assert.equal(cached.chooseVariant().id, 'small')
  now += 31000
  assert.equal(cached.chooseVariant().id, 'large')
  await cached.fetchPart(cached.chooseVariant(), 'segment-0.m4s', 0)
  assert.equal(cached.chooseVariant().id, 'large')
  cached.degrade()
  assert.equal(cached.chooseVariant().id, 'small')
})
