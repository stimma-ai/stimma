/**
 * Playback for one clip played where it stands, audio or video: the state and
 * handlers every small player shares, whatever it looks like. No volume UI of
 * its own: it follows the global channel for its kind and joins the playback
 * registry, so starting one clip pauses the last and leaving the view stops it.
 */
import { computed, onUnmounted, ref, watch, watchEffect, type Ref } from 'vue'
import { pauseOthers, useManagedMediaElement, useMediaPlayback } from './useMediaPlayback'
import { allowMobilePlayback } from './useMobilePlaybackLifecycle'

export function formatClock(seconds: number): string {
  if (!seconds || !Number.isFinite(seconds)) return '0:00'
  const mins = Math.floor(seconds / 60)
  const secs = Math.floor(seconds % 60)
  return `${mins}:${secs.toString().padStart(2, '0')}`
}

/** `knownDuration` is the length from the media facts, when there is one. */
export function useInlineClip(clipRef: Ref<HTMLMediaElement | null>, knownDuration: () => number | null | undefined) {
  const { audioMuted, audioVolume, videoVolume } = useMediaPlayback()
  useManagedMediaElement(clipRef)
  watchEffect(() => {
    const clip = clipRef.value
    if (!clip) return
    if (clip instanceof HTMLVideoElement) {
      // Video mute is for quiet loops. Pressing play on a clip asks to hear it,
      // so it is never silent (the same floor as a collection's speaker).
      clip.muted = false
      clip.volume = Math.max(0.05, videoVolume.value)
    } else {
      clip.muted = audioMuted.value
      clip.volume = audioVolume.value
    }
  })

  const isPlaying = ref(false)
  const failed = ref(false)
  const currentTime = ref(0)
  const loadedDuration = ref(0)
  const effectiveDuration = computed(() => knownDuration() || loadedDuration.value)
  const progress = computed(() => {
    const duration = effectiveDuration.value
    return duration > 0 ? Math.min(100, (currentTime.value / duration) * 100) : 0
  })

  // `timeupdate` only fires a few times a second, which makes the playhead
  // visibly step across a short wide band. Follow every frame while playing.
  let frame: number | null = null
  function tick() {
    if (clipRef.value) currentTime.value = clipRef.value.currentTime
    if (isPlaying.value) frame = requestAnimationFrame(tick)
  }
  function stopTicking() {
    if (frame !== null) cancelAnimationFrame(frame)
    frame = null
  }
  watch(isPlaying, playing => {
    stopTicking()
    if (playing) frame = requestAnimationFrame(tick)
  })
  onUnmounted(stopTicking)

  async function play() {
    allowMobilePlayback()
    const clip = clipRef.value
    if (!clip) return
    if (failed.value) {
      failed.value = false
      clip.load()
    }
    pauseOthers(clip)
    // A rejected play (paused again before it loaded, or a source that won't
    // load, which onError reports) leaves the clip stopped.
    try { await clip.play() } catch { /* handled by the element's events */ }
  }
  function togglePlay() {
    if (isPlaying.value) clipRef.value?.pause()
    else void play()
  }
  /** Move to a point along the clip, 0 to 1. */
  function seekTo(fraction: number) {
    const clip = clipRef.value
    if (!clip || effectiveDuration.value <= 0) return
    clip.currentTime = Math.max(0, Math.min(1, fraction)) * effectiveDuration.value
    currentTime.value = clip.currentTime
  }

  function readDuration() {
    const duration = clipRef.value?.duration
    if (duration && Number.isFinite(duration)) loadedDuration.value = duration
  }
  const clipEvents = {
    timeupdate: () => { if (clipRef.value) currentTime.value = clipRef.value.currentTime },
    loadedmetadata: readDuration,
    durationchange: readDuration,
    play: () => { isPlaying.value = true },
    pause: () => { isPlaying.value = false },
    // Back to the start, ready to be heard again.
    ended: () => {
      isPlaying.value = false
      if (clipRef.value) clipRef.value.currentTime = 0
      currentTime.value = 0
    },
    error: () => {
      isPlaying.value = false
      failed.value = true
    },
  }

  return { isPlaying, failed, currentTime, effectiveDuration, progress, play, togglePlay, seekTo, clipEvents }
}
