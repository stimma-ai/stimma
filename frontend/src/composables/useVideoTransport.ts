/**
 * Filmstrip transport for a looping video: play/pause, a frame-strip scrub
 * track with a live playhead, and a time ↔ frames readout. Shared by every
 * surface that shows a hero video (slideshow, chat artifact stage) so they
 * scrub and read out identically. Pair with <VideoTransportBar>.
 *
 * Playback may run through MseLoopPlayback, whose logical timeline differs
 * from the element's ever-advancing currentTime, so seeks and readouts go
 * through the controller whenever one is active.
 */
import { ref, computed, watch, onBeforeUnmount, onActivated, onDeactivated, type Ref } from 'vue'
import axios from 'axios'
import { getApiBase, getMediaApiBase } from '../apiConfig'
import { getCurrentProfileId } from './useProfile'
import { getCachedPin } from './usePinLock'
import { makeProfileKey } from '../utils/storageKeys'
import { allowMobilePlayback } from './useMobilePlaybackLifecycle'
import type { MseLoopPlayback } from '../utils/mseLoopPlayback'
import { syncedStorage } from '../utils/workspaceStore'

export interface VideoTransportSource {
  filePath: string
  // The media row's duration, shown until the element or controller reports one.
  duration?: number | null
}

export interface VideoTransportOptions {
  video: Ref<HTMLVideoElement | null>
  playback: () => MseLoopPlayback | null
  source: () => VideoTransportSource | null
  onControl?: (control: 'video_play' | 'video_pause' | 'video_scrub') => void
}

// Readout mode (time vs frames) is persisted in the same namespace as the prep
// frame picker so the click-to-toggle behavior matches everywhere.
const FRAME_MODE_KEY = 'slideshow'

export function useVideoTransport(opts: VideoTransportOptions) {
  const currentTime = ref(0)
  const duration = ref(0)
  const paused = ref(true)
  const fps = ref(0)
  const stripReady = ref(false)
  const stripFailed = ref(false)
  const scrubbing = ref(false)
  const displayMode = ref<'time' | 'frames'>('time')
  try {
    displayMode.value = syncedStorage.getItem(makeProfileKey('frame-mode', FRAME_MODE_KEY)) === 'frames' ? 'frames' : 'time'
  } catch { /* default to time */ }

  const filePath = computed(() => opts.source()?.filePath || '')
  // Debounce server-side ffprobe/ffmpeg work (video-info + frame-strip) so
  // rapidly stepping through videos in a slideshow never spawns a burst of
  // backend probes or saturates the connection pool for intermediate slides.
  const settledFilePath = ref('')
  let probeTimer: ReturnType<typeof setTimeout> | null = null
  let probeAbort: AbortController | null = null
  let probeCompletedFor = ''
  const PROBE_DEBOUNCE_MS = 180

  function cancelPendingProbe() {
    if (probeTimer !== null) {
      clearTimeout(probeTimer)
      probeTimer = null
    }
    if (probeAbort) {
      probeAbort.abort()
      probeAbort = null
    }
  }

  function scheduleProbe(fp: string) {
    cancelPendingProbe()
    if (!fp || !active) return
    probeTimer = setTimeout(async () => {
      probeTimer = null
      if (!active || filePath.value !== fp) return
      settledFilePath.value = fp
      const abort = new AbortController()
      probeAbort = abort
      try {
        const { data } = await axios.get('/api/generate/video-info', {
          params: { source_path: fp },
          signal: abort.signal,
        })
        if (abort.signal.aborted || filePath.value !== fp) return // navigated away mid-probe
        if (data.fps > 0) fps.value = data.fps
        if (data.duration > 0 && !(duration.value > 0)) duration.value = data.duration
        probeCompletedFor = fp
      } catch {
        if (!abort.signal.aborted && filePath.value === fp) probeCompletedFor = fp
      } finally {
        if (probeAbort === abort) probeAbort = null
      }
    }, PROBE_DEBOUNCE_MS)
  }

  // The track is the same server-rendered frame-strip montage the prep frame
  // picker uses; profile/pin ride along as query params because it loads via <img>.
  const stripUrl = computed(() => {
    if (!settledFilePath.value) return ''
    const profileId = getCurrentProfileId()
    const pin = getCachedPin(profileId)
    let u = `${getMediaApiBase()}/generate/frame-strip?source_path=${encodeURIComponent(settledFilePath.value)}&count=12&w=96&profile=${encodeURIComponent(profileId)}`
    if (pin) u += `&pin=${encodeURIComponent(pin)}`
    return u
  })

  watch(stripUrl, () => {
    stripReady.value = false
    stripFailed.value = false
  })

  const percent = computed(() => {
    if (duration.value <= 0) return 0
    return Math.min(100, Math.max(0, (currentTime.value / duration.value) * 100))
  })

  const label = computed(() => {
    if (displayMode.value === 'frames' && fps.value > 0) {
      const total = Math.max(1, Math.round(duration.value * fps.value))
      const idx = Math.min(total, Math.round(currentTime.value * fps.value) + 1)
      return `f ${idx}/${total}`
    }
    return `${formatTime(currentTime.value)} / ${formatTime(duration.value)}`
  })

  function formatTime(seconds: number) {
    const s = Math.max(0, seconds || 0)
    const m = Math.floor(s / 60)
    const rem = s - m * 60
    return `${m}:${rem.toFixed(1).padStart(4, '0')}`
  }

  function toggleDisplayMode() {
    displayMode.value = displayMode.value === 'frames' ? 'time' : 'frames'
    try {
      syncedStorage.setItem(makeProfileKey('frame-mode', FRAME_MODE_KEY), displayMode.value)
    } catch { /* ignore */ }
  }

  function togglePlayback() {
    allowMobilePlayback()
    const v = opts.video.value
    if (!v) return
    if (v.paused) {
      v.play().catch(() => { /* interrupted by teardown */ })
      opts.onControl?.('video_play')
    } else {
      v.pause()
      opts.onControl?.('video_pause')
    }
  }

  function seek(target: number) {
    const v = opts.video.value
    if (!v) return
    const playback = opts.playback()
    if (playback) playback.seekLogical(target)
    else v.currentTime = target
    currentTime.value = target
  }

  // Step one frame back/forward. Pauses playback, like every video editor.
  function stepFrame(dir: number) {
    const v = opts.video.value
    if (!v || duration.value <= 0) return
    if (!v.paused) v.pause()
    const step = fps.value > 0 ? 1 / fps.value : 0.04
    // Land one frame short of the end — seeking exactly to duration can show black.
    const maxT = Math.max(0, duration.value - step)
    const now = opts.playback()?.logicalCurrentTime ?? v.currentTime
    seek(Math.min(maxT, Math.max(0, now + dir * step)))
  }

  function seekFromPointer(e: PointerEvent) {
    const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
    const frac = r.width > 0 ? Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) : 0
    if (duration.value <= 0) return
    seek(frac * duration.value)
  }

  function onPointerDown(e: PointerEvent) {
    e.preventDefault()
    e.stopPropagation()
    document.body.style.userSelect = 'none'
    ;(e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId)
    scrubbing.value = true
    seekFromPointer(e)
  }

  function onPointerMove(e: PointerEvent) {
    if (!scrubbing.value) return
    e.preventDefault()
    seekFromPointer(e)
  }

  function onPointerUp(e: PointerEvent) {
    if (!scrubbing.value) return
    scrubbing.value = false
    document.body.style.userSelect = ''
    seekFromPointer(e)
    opts.onControl?.('video_scrub')
  }

  function onPointerCancel() {
    scrubbing.value = false
    document.body.style.userSelect = ''
  }

  // Keep playhead/timecode live while the video is visibly playing. When
  // paused or hidden, stop the rAF loop so idle videos use 0% renderer CPU;
  // media events still keep time/duration/paused synchronized.
  let raf: number | null = null
  let active = true

  function sample() {
    const v = opts.video.value
    if (!v) return
    const playback = opts.playback()
    if (!scrubbing.value) currentTime.value = playback?.logicalCurrentTime ?? v.currentTime ?? 0
    if ((playback?.duration ?? 0) > 0) duration.value = playback!.duration
    else if (Number.isFinite(v.duration) && v.duration > 0) duration.value = v.duration
    paused.value = v.paused
  }

  function tick() {
    raf = null
    const v = opts.video.value
    if (!v || !active) return
    sample()
    const hidden = typeof document !== 'undefined' && document.hidden
    if ((!v.paused || scrubbing.value) && !hidden) {
      raf = requestAnimationFrame(tick)
    }
  }

  function syncPolling() {
    const v = opts.video.value
    const hidden = typeof document !== 'undefined' && document.hidden
    if (v && active && (!v.paused || scrubbing.value) && !hidden) {
      if (raf == null) raf = requestAnimationFrame(tick)
    } else {
      stopPolling()
    }
  }

  function stopPolling() {
    if (raf != null) {
      cancelAnimationFrame(raf)
      raf = null
    }
  }

  function onMediaEvent() {
    sample()
    syncPolling()
  }

  function onVisibilityChange() {
    if (typeof document !== 'undefined' && !document.hidden) sample()
    syncPolling()
  }

  let wiredVideo: HTMLVideoElement | null = null
  function unwireVideo() {
    if (!wiredVideo) return
    for (const ev of ['play', 'pause', 'ended', 'seeked', 'loadedmetadata', 'durationchange', 'timeupdate']) {
      wiredVideo.removeEventListener(ev, onMediaEvent)
    }
    wiredVideo = null
  }
  function wireVideo(v: HTMLVideoElement | null) {
    unwireVideo()
    if (!v) return
    wiredVideo = v
    for (const ev of ['play', 'pause', 'ended', 'seeked', 'loadedmetadata', 'durationchange', 'timeupdate']) {
      v.addEventListener(ev, onMediaEvent)
    }
    sample()
    syncPolling()
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }

  watch(opts.video, (v) => {
    wireVideo(v)
  }, { immediate: true })
  onActivated(() => {
    active = true
    sample()
    syncPolling()
    // Resume unfinished probe work cancelled during KeepAlive deactivation.
    if (filePath.value && probeCompletedFor !== filePath.value) {
      scheduleProbe(filePath.value)
    }
  })
  onDeactivated(() => {
    active = false
    stopPolling()
    cancelPendingProbe()
  })
  onBeforeUnmount(() => {
    active = false
    stopPolling()
    cancelPendingProbe()
    unwireVideo()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    // Undo a mid-scrub userSelect lock.
    if (scrubbing.value) document.body.style.userSelect = ''
  })

  // fps comes from a one-shot server probe (media rows only carry duration);
  // frames mode falls back to time until it arrives.
  watch(filePath, (fp) => {
    cancelPendingProbe()
    fps.value = 0
    currentTime.value = 0
    duration.value = opts.source()?.duration || 0
    settledFilePath.value = ''
    probeCompletedFor = ''
    if (!fp) return
    scheduleProbe(fp)
  }, { immediate: true })

  return {
    currentTime,
    duration,
    paused,
    fps,
    scrubbing,
    stripUrl,
    stripReady,
    stripFailed,
    displayMode,
    percent,
    label,
    togglePlayback,
    stepFrame,
    toggleDisplayMode,
    onPointerDown,
    onPointerMove,
    onPointerUp,
    onPointerCancel,
  }
}

export type VideoTransport = ReturnType<typeof useVideoTransport>
