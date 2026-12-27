import assert from 'node:assert/strict'
import test from 'node:test'
import { MseLoopPlayback } from './mseLoopPlayback.js'
import { SegmentedLoopPlayback } from './segmentedLoopPlayback.js'

class FakeEventTarget extends EventTarget {}

function installDomGlobals(t) {
  const originals = {
    window: globalThis.window,
    document: globalThis.document,
    MediaSource: globalThis.MediaSource,
    URL: globalThis.URL,
    fetch: globalThis.fetch,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
  }
  let rafSeq = 0
  const rafScheduled = new Map()
  const rafCount = { scheduled: 0, cancelled: 0 }

  const fakeDoc = Object.assign(new FakeEventTarget(), { hidden: false })
  globalThis.document = fakeDoc
  globalThis.requestAnimationFrame = (cb) => {
    const id = ++rafSeq
    rafCount.scheduled++
    rafScheduled.set(id, cb)
    return id
  }
  globalThis.cancelAnimationFrame = (id) => {
    if (rafScheduled.delete(id)) rafCount.cancelled++
  }
  const RealURL = globalThis.URL
  globalThis.URL = Object.assign(
    function FakeURL(...args) { return new RealURL(...args) },
    {
      createObjectURL: () => 'blob:fake-mse',
      revokeObjectURL: () => {},
    },
  )

  t.after(() => {
    Object.assign(globalThis, originals)
  })
  return { rafScheduled, rafCount, fakeDoc }
}

function makeFakeVideo() {
  const video = Object.assign(new FakeEventTarget(), {
    paused: false,
    currentTime: 0,
    readyState: 4,
    src: '',
    style: {},
    play() { this.paused = false; this.dispatchEvent(new Event('play')); return Promise.resolve() },
    pause() { this.paused = true; this.dispatchEvent(new Event('pause')) },
    removeAttribute(name) { if (name === 'src') this.src = '' },
    load() {},
  })
  return video
}

test('MseLoopPlayback stops rAF when paused and skips redundant maintenance allocations', async (t) => {
  const { rafScheduled, rafCount } = installDomGlobals(t)

  class FakeSourceBuffer extends FakeEventTarget {
    constructor() {
      super()
      this.mode = 'segments'
      this.updating = false
      this.appends = 0
      this.buffered = {
        length: 1,
        start: () => 0,
        end: () => this.appends * 2,
      }
    }
    appendBuffer() {
      this.appends++
      queueMicrotask(() => this.dispatchEvent(new Event('updateend')))
    }
    remove() {
      queueMicrotask(() => this.dispatchEvent(new Event('updateend')))
    }
    abort() {}
  }

  class FakeMediaSource extends FakeEventTarget {
    constructor() {
      super()
      this.readyState = 'open'
      this.removedBuffers = []
      queueMicrotask(() => this.dispatchEvent(new Event('sourceopen')))
    }
    static isTypeSupported() { return true }
    addSourceBuffer() {
      this.sb = new FakeSourceBuffer()
      return this.sb
    }
    removeSourceBuffer(sb) { this.removedBuffers.push(sb) }
  }

  globalThis.MediaSource = FakeMediaSource
  globalThis.window = { MediaSource: FakeMediaSource, location: { href: 'http://localhost/' } }
  globalThis.fetch = async (url) => {
    if (String(url).includes('playback') || String(url).includes('manifest')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ duration: 2, mime_type: 'video/mp4', streaming: false, has_audio: false }),
      }
    }
    return {
      ok: true,
      status: 200,
      arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer,
    }
  }

  const video = makeFakeVideo()
  const playback = new MseLoopPlayback(video, {
    playback: 'http://localhost/playback',
    manifest: 'http://localhost/manifest',
    init: 'http://localhost/init',
    segment: 'http://localhost/segment',
  })

  await playback.start()
  assert.equal(rafScheduled.size, 1, 'rAF runs while playing')

  // Buffer is already full (3 loops = 6s ahead, threshold = 3s): _tick must
  // not spawn a new maintenance promise on playback.operation.
  const opBefore = playback.operation
  const [firstId, firstCb] = [...rafScheduled.entries()][0]
  rafScheduled.delete(firstId)
  firstCb()
  assert.equal(playback.operation, opBefore, 'no maintenance promise allocated when buffer is satisfied')

  // Pausing immediately stops the rAF loop so idle videos use 0% CPU.
  video.pause()
  assert.equal(rafScheduled.size, 0, 'rAF stops immediately on pause')

  const scheduledBefore = rafCount.scheduled
  video.play()
  assert.equal(rafScheduled.size, 1, 'rAF resumes on play')
  assert.equal(rafCount.scheduled, scheduledBefore + 1)

  playback.destroy()
  assert.equal(rafScheduled.size, 0, 'destroy cancels rAF')
  assert.equal(video.src, '', 'destroy clears video src')
})

test('MseLoopPlayback aborts cleanly mid-sourceopen without throwing or leaking', async (t) => {
  installDomGlobals(t)

  class NeverOpensMediaSource extends FakeEventTarget {
    constructor() {
      super()
      this.readyState = 'closed'
    }
    static isTypeSupported() { return true }
  }

  globalThis.MediaSource = NeverOpensMediaSource
  globalThis.window = { MediaSource: NeverOpensMediaSource, location: { href: 'http://localhost/' } }
  globalThis.fetch = async (url) => {
    if (String(url).includes('playback') || String(url).includes('manifest')) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ duration: 2, mime_type: 'video/mp4', streaming: false, has_audio: false }),
      }
    }
    return {
      ok: true,
      status: 200,
      arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer,
    }
  }

  const errors = []
  const video = makeFakeVideo()
  const playback = new MseLoopPlayback(video, {
    playback: 'http://localhost/playback',
    manifest: 'http://localhost/manifest',
    init: 'http://localhost/init',
    segment: 'http://localhost/segment',
  }, {
    onError: (err) => errors.push(err),
  })

  const startPromise = playback.start()
  // Allow fetches to settle so start() is awaiting sourceopen.
  await new Promise((resolve) => setTimeout(resolve, 10))
  playback.destroy()
  await startPromise

  assert.deepEqual(errors, [], 'aborting mid-sourceopen must not surface onError')
})

test('SegmentedLoopPlayback.destroy aborts and removes its SourceBuffer', async (t) => {
  installDomGlobals(t)
  let aborted = false
  let removed = false
  const fakeBuffer = {
    updating: true,
    abort() { aborted = true },
  }
  const fakeSource = Object.assign(new FakeEventTarget(), {
    readyState: 'open',
    removeSourceBuffer(buf) {
      if (buf === fakeBuffer) removed = true
    },
  })
  const video = makeFakeVideo()
  const seg = new SegmentedLoopPlayback(
    { video, urls: { playback: 'http://localhost/playback' }, shouldPlay: () => true },
    { duration: 20, segment_duration: 2, segment_count: 10, mime_type: 'video/mp4', renditions: [{ id: 'small', bandwidth: 500_000 }] },
  )
  seg.source = fakeSource
  seg.buffer = fakeBuffer

  seg.destroy()
  assert.equal(aborted, true, 'destroy aborts updating SourceBuffer')
  assert.equal(removed, true, 'destroy removes SourceBuffer from open MediaSource')
  assert.equal(seg.buffer, null)
  assert.equal(seg.source, null)
})

test('SegmentedLoopPlayback queues a paused seek after an in-flight fetch aborts', async (t) => {
  installDomGlobals(t)
  const fetchedUrls = []
  let firstAbortPromiseResolve
  const firstFetchStarted = new Promise((resolve) => { firstAbortPromiseResolve = resolve })

  globalThis.window = { location: { href: 'http://localhost/' } }
  globalThis.fetch = (url, opts = {}) => {
    fetchedUrls.push(String(url))
    if (fetchedUrls.length === 1) {
      firstAbortPromiseResolve()
      return new Promise((_, reject) => {
        opts.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
      })
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      arrayBuffer: async () => new Uint8Array([1, 2, 3, 4]).buffer,
    })
  }

  const video = makeFakeVideo()
  video.paused = true
  video.currentTime = 0
  const appended = []
  const fakeBuffer = Object.assign(new FakeEventTarget(), {
    mode: 'segments',
    timestampOffset: 0,
    buffered: { length: 0, start: () => 0, end: () => 0 },
    appendBuffer(bytes) {
      appended.push(bytes.byteLength)
      queueMicrotask(() => this.dispatchEvent(new Event('updateend')))
    },
    remove() {
      queueMicrotask(() => this.dispatchEvent(new Event('updateend')))
    },
    abort() {},
  })
  const seg = new SegmentedLoopPlayback(
    { video, urls: { playback: 'http://localhost/playback' }, shouldPlay: () => false },
    {
      duration: 20,
      segment_duration: 2,
      segment_count: 10,
      mime_type: 'video/mp4',
      renditions: [{ id: 'small', bandwidth: 500_000 }],
    },
  )
  seg.source = Object.assign(new FakeEventTarget(), {
    readyState: 'open',
    setLiveSeekableRange() {},
    removeSourceBuffer() {},
  })
  seg.buffer = fakeBuffer
  seg.variant = 'small'

  // Start a fetch for segment-0, then seek to t=10s (segment-5) while paused.
  seg.queue()
  await firstFetchStarted
  video.currentTime = 10
  seg.onSeek()
  await new Promise((resolve) => setTimeout(resolve, 30))

  assert.ok(fetchedUrls.some((u) => u.endsWith('/segment-0.m4s')), 'initial fetch started for segment-0')
  assert.ok(fetchedUrls.some((u) => u.endsWith('/segment-5.m4s')), 'paused seek queued and fetched segment-5 after abort settled')
  assert.ok(appended.length >= 1, 'new seek segment appended')
  seg.destroy()
})

test('MseLoopPlayback.destroy cancels pending requestVideoFrameCallback reveal hook', async (t) => {
  installDomGlobals(t)
  let cancelledId = null
  const video = makeFakeVideo()
  video.requestVideoFrameCallback = () => 42
  video.cancelVideoFrameCallback = (id) => { cancelledId = id }
  const playback = new MseLoopPlayback(video, {
    playback: 'http://localhost/playback',
    manifest: 'http://localhost/manifest',
    init: 'http://localhost/init',
    segment: 'http://localhost/segment',
  }, { applyFaceCrop: true })
  playback.hidOpacity = true
  playback._revealOnFirstFrame()
  playback.destroy()
  assert.equal(cancelledId, 42, 'destroy cancels pending video frame reveal callback')
})
