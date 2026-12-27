// A video built from clips, in the slideshow: its controls sit in the side
// panel, and unsaved changes play live from the clips in place of the saved
// file. The editor is the one the chat's split view uses, so the draft, undo
// and the playhead carry over between the two.
import { computed, effectScope, onBeforeUnmount, onDeactivated, ref, shallowRef, watch, type EffectScope, type Ref } from 'vue'
import { productionsEnabled } from './useExperimentalProductions'
import { isProductionRevision } from './detect'
import { createProductionEditor, type ProductionEditor } from './useProductionEditor'
import type { VideoTransport } from '../composables/useVideoTransport'

export interface SlideshowProductionOptions {
  /** The slide shown, or null when its controls don't apply. */
  item: () => Record<string, any> | null | undefined
  /** The saved file has loaded: the live picture may take its place. */
  ready: () => boolean
  muted: Ref<boolean>
  volume: Ref<number>
  /** Videos start on their own here. */
  autoplay: () => boolean
  /** The saved file's transport; the live picture carries on from it. */
  transport: VideoTransport
}

// Editors are handed down by provide, so each needs components of its own.
let editors = 0
type KeyedEditor = ProductionEditor & { key: number }

export function useSlideshowProduction({ item, ready, muted, volume, autoplay, transport: saved }: SlideshowProductionOptions) {
  const editor = shallowRef<KeyedEditor | null>(null)
  let scope: EffectScope | null = null

  const target = computed(() => {
    const it = item()
    if (!productionsEnabled.value || !it || !isProductionRevision(it as any)) return null
    return `${it.asset_id ?? ''}/${it.media_id ?? it.id}`
  })

  function close() {
    editor.value?.dispose()
    editor.value = null
    scope?.stop()
    scope = null
  }

  watch(target, (key) => {
    close()
    if (!key) return
    const it = item()!
    const mediaId = Number(it.media_id ?? it.id)
    const assetId = it.asset_id != null ? Number(it.asset_id) : null
    scope = effectScope(true)
    const created = scope.run(() => createProductionEditor({ mediaId: () => mediaId, assetId: () => assetId, chatId: () => null }))!
    const next = Object.assign(created, { key: ++editors })
    next.setLoop(true)
    next.setMuted(muted.value)
    next.setVolume(volume.value)
    editor.value = next
    void next.load()
  }, { immediate: true })
  watch(muted, (value) => editor.value?.setMuted(value))
  watch(volume, (value) => editor.value?.setVolume(value))
  onDeactivated(() => editor.value?.pause())
  onBeforeUnmount(close)

  const hasControls = computed(() => !!editor.value && ((editor.value.state.timeline?.params.length ?? 0) > 0 || editor.value.dirty.value))
  /** Unsaved changes are on screen instead of the saved file. */
  const live = computed(() => !!editor.value && editor.value.dirty.value && !!editor.value.state.timeline && ready())

  // The live picture picks up where the saved file was, playing if it
  // was or was about to.
  watch(live, (on) => {
    const current = editor.value
    if (!on || !current) return
    const playing = !saved.paused.value || (saved.currentTime.value === 0 && autoplay())
    current.seek(saved.currentTime.value)
    if (!playing) return
    const stop = watch(current.player, (player) => {
      if (!player) return
      current.play()
      queueMicrotask(() => stop())
    }, { flush: 'post', immediate: true })
  }, { flush: 'sync' })

  // ---- the same transport bar, driven by the live picture -------------------------------

  const state = () => editor.value?.state
  const duration = computed(() => state()?.timeline?.duration || 0)
  const fps = computed(() => state()?.timeline?.fps || 24)
  const currentTime = computed(() => state()?.t || 0)
  const scrubbing = ref(false)
  function scrub(e: PointerEvent) {
    const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
    if (r.width > 0) editor.value?.seek(Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) * duration.value)
  }
  const clock = (s: number) => `${Math.floor(s / 60)}:${(s % 60).toFixed(1).padStart(4, '0')}`
  const transport = {
    ...saved,
    currentTime, duration, fps, scrubbing,
    paused: computed(() => !state()?.playing),
    // The strip pictures the saved file, whose cuts may have moved.
    stripUrl: computed(() => ''),
    percent: computed(() => (duration.value > 0 ? Math.min(100, (currentTime.value / duration.value) * 100) : 0)),
    label: computed(() => {
      if (saved.displayMode.value !== 'frames') return `${clock(currentTime.value)} / ${clock(duration.value)}`
      const total = Math.max(1, Math.round(duration.value * fps.value))
      return `f ${Math.min(total, Math.floor(currentTime.value * fps.value + 1e-6) + 1)}/${total}`
    }),
    togglePlayback: () => editor.value?.togglePlayback(),
    stepFrame: (dir: number) => editor.value?.stepFrames(dir),
    onPointerDown(e: PointerEvent) {
      e.preventDefault()
      e.stopPropagation()
      ;(e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId)
      scrubbing.value = true
      scrub(e)
    },
    onPointerMove(e: PointerEvent) { if (scrubbing.value) scrub(e) },
    onPointerUp() { scrubbing.value = false },
    onPointerCancel() { scrubbing.value = false },
  } as unknown as VideoTransport

  return { editor, hasControls, live, transport }
}
