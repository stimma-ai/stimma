import { SegmentedLoopPlayback } from './segmentedLoopPlayback.js'
import { appendBuffer, removeBuffer, mediaOperation } from './mseBuffers.js'

const DEFAULT_INITIAL_LOOPS = 3
const DEFAULT_APPEND_LOOPS = 2
const DEFAULT_BUFFER_AHEAD_LOOPS = 1.5
const DEFAULT_RETAIN_BEHIND_LOOPS = 1

export class MseLoopPlayback {
  constructor(video, urls, options = {}) {
    this.video = video
    this.urls = urls
    this.onBoundary = options.onBoundary || null
    this.onReady = options.onReady || null
    this.onError = options.onError || null
    this.onMaintenanceError = options.onMaintenanceError || null
    // Some players live in KeepAlive-cached views. Their async MSE startup can
    // finish after the view has been deactivated, so let the owner veto the
    // final play() instead of briefly reviving hidden media.
    this.shouldPlay = options.shouldPlay || (() => true)
    // Align an object-fit: cover video with its face-cropped thumbnail. Only
    // correct for square containers; leave off for contain/full-frame players.
    // Also keeps the video invisible until a frame has actually been presented:
    // the compositor can paint the first frame before a just-set object-position
    // reaches the video layer, which reads as a one-frame position jump.
    this.applyFaceCrop = options.applyFaceCrop || false
    this.appliedObjectPosition = false
    this.hidOpacity = false
    this.initialLoops = options.initialLoops || DEFAULT_INITIAL_LOOPS
    this.appendLoops = options.appendLoops || DEFAULT_APPEND_LOOPS
    this.bufferAheadLoops = options.bufferAheadLoops || DEFAULT_BUFFER_AHEAD_LOOPS
    this.retainBehindLoops = options.retainBehindLoops || DEFAULT_RETAIN_BEHIND_LOOPS
    this.duration = 0
    this.hasAudio = false
    this.destroyed = false
    this.appendedLoops = 0
    this.lastObservedLoop = 0
    this.objectUrl = null
    this.mediaSource = null
    this.sourceBuffer = null
    this.segmentBytes = null
    this.operation = Promise.resolve()
    this.raf = null
    this.revealTimer = null
    this.revealVfcId = null
    this.revealLoadedDataHandler = null
    this.maintenancePending = false
    this.abort = new AbortController()
    this.streamingPlayback = null
    this.listenersAttached = false
    this._onPlay = () => this._syncPump()
    this._onPause = () => this._stopRaf()
    this._onTimeUpdate = () => this._checkLoopAndMaintain()
    this._onSeeking = () => this._checkLoopAndMaintain()
    this._onVisibility = () => this._syncPump()
  }

  get logicalCurrentTime() {
    if (!(this.duration > 0)) return 0
    const value = this.video.currentTime % this.duration
    return value < 0 ? value + this.duration : value
  }

  seekLogical(seconds) {
    if (this.streamingPlayback) return this.streamingPlayback.seekLogical(seconds)
    if (!(this.duration > 0)) return
    const max = Math.max(0, this.duration - 0.000_001)
    const logical = Math.min(max, Math.max(0, seconds))
    const loopStart = Math.floor(this.video.currentTime / this.duration) * this.duration
    this.video.currentTime = loopStart + logical
  }

  async start() {
    try {
      let manifestResponse = await fetch(this.urls.playback || this.urls.manifest, { signal: this.abort.signal })
      // A newly cached UI may still be connected to an older server.
      if (manifestResponse.status === 404 && this.urls.playback) {
        manifestResponse = await fetch(this.urls.manifest, { signal: this.abort.signal })
      }
      if (!manifestResponse.ok) throw new Error(`MSE preparation failed (${manifestResponse.status})`)
      const manifest = await manifestResponse.json()
      if (this.destroyed) return
      this.duration = Number(manifest.duration)
      if (!(this.duration > 0)) throw new Error('MSE manifest has no valid duration')
      this.hasAudio = Boolean(manifest.has_audio)

      if (this.applyFaceCrop && manifest.face_object_position) {
        const { x, y } = manifest.face_object_position
        this.video.style.objectPosition = `${x}% ${y}%`
        this.appliedObjectPosition = true
      }
      if (this.applyFaceCrop) {
        // Opacity (not display) so decode and frame presentation still run;
        // the matching thumbnail stays visible underneath until we reveal.
        this.video.style.opacity = '0'
        this.hidOpacity = true
      }

      if (manifest.streaming) {
        this.streamingPlayback = new SegmentedLoopPlayback(this, manifest)
        await this.streamingPlayback.start()
        return
      }
      if (!('MediaSource' in window)) throw new Error('Media Source Extensions are unavailable')
      if (!MediaSource.isTypeSupported(manifest.mime_type)) {
        throw new Error(`MSE codec is unsupported: ${manifest.mime_type}`)
      }
      const [initResponse, segmentResponse] = await Promise.all([
        fetch(this.urls.init, { signal: this.abort.signal }),
        fetch(this.urls.segment, { signal: this.abort.signal }),
      ])
      if (!initResponse.ok || !segmentResponse.ok) throw new Error('MSE media segment fetch failed')
      const [initBytes, segmentBytes] = await Promise.all([
        initResponse.arrayBuffer(),
        segmentResponse.arrayBuffer(),
      ])
      if (this.destroyed) return
      this.segmentBytes = segmentBytes

      this.mediaSource = new MediaSource()
      this.objectUrl = URL.createObjectURL(this.mediaSource)
      await mediaOperation(this.mediaSource, 'sourceopen', () => {
        this.video.src = this.objectUrl
      }, this.abort.signal)
      if (this.destroyed) return

      this.sourceBuffer = this.mediaSource.addSourceBuffer(manifest.mime_type)
      this.sourceBuffer.mode = 'sequence'
      await appendBuffer(this.sourceBuffer, initBytes, this.abort.signal)
      await this._appendLoopBatch(this.initialLoops)
      if (this.destroyed) return

      this.lastObservedLoop = Math.floor(this.video.currentTime / this.duration)
      this._attachPumpListeners()
      this._syncPump()
      this.onReady?.(this)
      if (this.hidOpacity) this._revealOnFirstFrame()
      if (this.shouldPlay()) await this.video.play().catch(() => {})
      if (!this.destroyed) this._syncPump()
    } catch (error) {
      if (!this.destroyed) this.onError?.(error)
      if (!this.destroyed) throw error
    }
  }

  _attachPumpListeners() {
    if (this.listenersAttached) return
    this.listenersAttached = true
    this.video.addEventListener('play', this._onPlay)
    this.video.addEventListener('pause', this._onPause)
    this.video.addEventListener('timeupdate', this._onTimeUpdate)
    this.video.addEventListener('seeking', this._onSeeking)
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this._onVisibility)
    }
  }

  _detachPumpListeners() {
    if (!this.listenersAttached) return
    this.listenersAttached = false
    this.video.removeEventListener('play', this._onPlay)
    this.video.removeEventListener('pause', this._onPause)
    this.video.removeEventListener('timeupdate', this._onTimeUpdate)
    this.video.removeEventListener('seeking', this._onSeeking)
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this._onVisibility)
    }
  }

  _stopRaf() {
    if (this.raf != null) {
      cancelAnimationFrame(this.raf)
      this.raf = null
    }
  }

  _syncPump() {
    if (this.destroyed) return
    const hidden = typeof document !== 'undefined' && document.hidden
    // Only run the 60fps loop while visibly playing. When paused, CPU usage
    // is 0; when hidden but still playing (e.g. audible playback), timeupdate
    // keeps the buffer topped up at ~4 Hz without burning rAF ticks.
    if (!this.video.paused && !hidden) {
      if (this.raf == null) this.raf = requestAnimationFrame(this._tick)
    } else {
      this._stopRaf()
    }
  }

  _clearRevealHooks() {
    if (this.revealTimer != null) {
      clearTimeout(this.revealTimer)
      this.revealTimer = null
    }
    if (this.revealVfcId != null) {
      try { this.video.cancelVideoFrameCallback?.(this.revealVfcId) } catch { /* ignore */ }
      this.revealVfcId = null
    }
    if (this.revealLoadedDataHandler) {
      this.video.removeEventListener('loadeddata', this.revealLoadedDataHandler)
      this.revealLoadedDataHandler = null
    }
  }

  _revealOnFirstFrame() {
    this._clearRevealHooks()
    const reveal = () => {
      this._clearRevealHooks()
      if (this.destroyed || !this.hidOpacity) return
      this.video.style.opacity = ''
      this.hidOpacity = false
    }
    if (typeof this.video.requestVideoFrameCallback === 'function') {
      this.revealVfcId = this.video.requestVideoFrameCallback(() => reveal())
      // Backstop in case frame callbacks are throttled — the thumbnail
      // matches the video framing, so a late reveal is invisible anyway.
      this.revealTimer = setTimeout(reveal, 500)
    } else if (this.video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
      reveal()
    } else {
      this.revealLoadedDataHandler = reveal
      this.video.addEventListener('loadeddata', reveal, { once: true })
    }
  }

  async _appendLoopBatch(count) {
    for (let index = 0; index < count; index += 1) {
      if (this.destroyed) return
      // Give WebKit a fresh backing store for each repeated fragment so every
      // append is parsed as an independent sequence group.
      await appendBuffer(this.sourceBuffer, this.segmentBytes.slice(0), this.abort.signal)
      this.appendedLoops += 1
    }
  }

  _needsMaintenance() {
    if (!this.sourceBuffer || !(this.duration > 0)) return false
    const buffered = this.sourceBuffer.buffered
    const bufferedEnd = buffered.length ? buffered.end(buffered.length - 1) : 0
    if (bufferedEnd - this.video.currentTime < this.duration * this.bufferAheadLoops) return true
    const currentLoop = Math.floor(this.video.currentTime / this.duration)
    const removeBefore = Math.max(0, (currentLoop - this.retainBehindLoops) * this.duration)
    if (removeBefore > 0 && buffered.length && removeBefore > buffered.start(0)) return true
    return false
  }

  _queueMaintenance() {
    if (this.maintenancePending || this.destroyed || !this.sourceBuffer) return
    if (!this._needsMaintenance()) return
    this.maintenancePending = true
    this.operation = this.operation.then(async () => {
      if (this.destroyed || !this.sourceBuffer) return
      const bufferedEnd = this.sourceBuffer.buffered.length
        ? this.sourceBuffer.buffered.end(this.sourceBuffer.buffered.length - 1)
        : 0
      if (bufferedEnd - this.video.currentTime < this.duration * this.bufferAheadLoops) {
        await this._appendLoopBatch(this.appendLoops)
      }
      if (this.destroyed || !this.sourceBuffer) return

      const currentLoop = Math.floor(this.video.currentTime / this.duration)
      const removeBefore = Math.max(0, (currentLoop - this.retainBehindLoops) * this.duration)
      if (removeBefore > 0 && this.sourceBuffer.buffered.length) {
        const bufferedStart = this.sourceBuffer.buffered.start(0)
        if (removeBefore > bufferedStart) {
          await removeBuffer(this.sourceBuffer, bufferedStart, removeBefore, this.abort.signal)
        }
      }
    }).catch((error) => {
      if (!this.destroyed && error?.name !== 'AbortError') this.onMaintenanceError?.(error)
    }).finally(() => {
      this.maintenancePending = false
    })
  }

  _checkLoopAndMaintain() {
    if (this.destroyed || !(this.duration > 0)) return
    const currentLoop = Math.floor(this.video.currentTime / this.duration)
    if (currentLoop > this.lastObservedLoop) {
      for (let loop = this.lastObservedLoop + 1; loop <= currentLoop; loop += 1) {
        this.onBoundary?.({ loop, playback: this })
      }
      this.lastObservedLoop = currentLoop
    } else if (currentLoop < this.lastObservedLoop) {
      this.lastObservedLoop = currentLoop
    }
    this._queueMaintenance()
  }

  _tick = () => {
    this.raf = null
    if (this.destroyed) return
    this._checkLoopAndMaintain()
    const hidden = typeof document !== 'undefined' && document.hidden
    if (!this.destroyed && !this.video.paused && !hidden) {
      this.raf = requestAnimationFrame(this._tick)
    }
  }

  destroy() {
    if (this.destroyed) return
    this.destroyed = true
    this.abort.abort()
    this._detachPumpListeners()
    this._stopRaf()
    this._clearRevealHooks()
    this.streamingPlayback?.destroy()
    this.streamingPlayback = null
    this.video.pause()

    try {
      if (this.sourceBuffer?.updating) this.sourceBuffer.abort()
      if (this.mediaSource?.readyState === 'open' && this.sourceBuffer) {
        this.mediaSource.removeSourceBuffer(this.sourceBuffer)
      }
    } catch { /* teardown is best-effort */ }

    // Recycled tiles reuse the same <video> element for other items — clear
    // any per-item framing or reveal state we applied.
    if (this.appliedObjectPosition) {
      this.video.style.objectPosition = ''
      this.appliedObjectPosition = false
    }
    if (this.hidOpacity) {
      this.video.style.opacity = ''
      this.hidOpacity = false
    }

    this.video.removeAttribute('src')
    this.video.load()
    if (this.objectUrl) URL.revokeObjectURL(this.objectUrl)
    this.objectUrl = null
    this.sourceBuffer = null
    this.mediaSource = null
    this.segmentBytes = null
  }
}
