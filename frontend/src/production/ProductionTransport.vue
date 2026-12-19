<template>
  <div class="flex min-w-0 items-center gap-2 px-1" data-testid="production-transport">
    <IconButton :title="state.playing ? 'Pause' : 'Play'" :aria-label="state.playing ? 'Pause' : 'Play'" :disabled="!state.timeline" @click="editor.togglePlayback()">
      <PauseIcon v-if="state.playing" class="h-icon-canvas w-icon-canvas" />
      <PlayIcon v-else class="h-icon-canvas w-icon-canvas" />
    </IconButton>
    <span class="flex-none whitespace-nowrap font-mono text-xs tabular-nums text-content-secondary" data-testid="production-time">
      {{ formatClock(state.t) }}<span class="text-content-muted"> / {{ formatClock(duration) }}</span>
    </span>
    <!-- The scrubber: drag or click to move through the whole video. -->
    <div
      ref="trackRef"
      class="group relative flex h-7 min-w-[48px] flex-1 cursor-pointer touch-none items-center rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11"
      role="slider"
      tabindex="0"
      aria-label="Position"
      :aria-valuemin="0"
      :aria-valuemax="Math.round(duration * 10) / 10"
      :aria-valuenow="Math.round(state.t * 10) / 10"
      :aria-valuetext="formatClock(state.t)"
      @pointerdown="onDown"
      @keydown="onKey"
    >
      <div class="relative h-1 w-full rounded-full bg-overlay-medium">
        <div class="absolute inset-y-0 left-0 rounded-full bg-content-secondary" :style="{ width: percent + '%' }" />
        <div class="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-content" :style="{ left: percent + '%' }" />
      </div>
    </div>
    <IconButton :title="state.muted ? 'Unmute' : 'Mute'" :aria-label="state.muted ? 'Unmute' : 'Mute'" :class="state.muted ? '' : '!text-live'" @click="editor.setMuted(!state.muted)">
      <SpeakerXMarkIcon v-if="state.muted" class="h-icon-nav w-icon-nav" />
      <SpeakerWaveIcon v-else class="h-icon-nav w-icon-nav" />
    </IconButton>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { PlayIcon, PauseIcon } from '@heroicons/vue/24/solid'
import { SpeakerWaveIcon, SpeakerXMarkIcon } from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { formatClock } from './timeline'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const state = editor.state
const trackRef = ref<HTMLElement | null>(null)
const duration = computed(() => state.timeline?.duration || 0)
const percent = computed(() => (duration.value > 0 ? Math.min(100, (state.t / duration.value) * 100) : 0))

function seekAt(x: number) {
  const r = trackRef.value?.getBoundingClientRect()
  if (!r || r.width <= 0) return
  editor.seek(((x - r.left) / r.width) * duration.value)
}
function onDown(e: PointerEvent) {
  if (!duration.value) return
  const el = e.currentTarget as HTMLElement
  el.setPointerCapture?.(e.pointerId)
  seekAt(e.clientX)
  const move = (ev: PointerEvent) => seekAt(ev.clientX)
  const up = () => {
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', up)
    el.removeEventListener('pointercancel', up)
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', up)
  el.addEventListener('pointercancel', up)
}
function onKey(e: KeyboardEvent) {
  const step = e.shiftKey ? 5 : 1
  if (e.key === 'ArrowLeft') { e.preventDefault(); editor.seek(state.t - step) }
  else if (e.key === 'ArrowRight') { e.preventDefault(); editor.seek(state.t + step) }
  else if (e.key === 'Home') { e.preventDefault(); editor.seek(0) }
  else if (e.key === 'End') { e.preventDefault(); editor.seek(duration.value) }
}
</script>
