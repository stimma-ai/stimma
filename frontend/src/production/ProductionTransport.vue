<template>
  <div ref="rootRef" class="flex min-w-0 flex-wrap items-center gap-x-1 gap-y-0.5 px-1" data-testid="production-transport">
    <div class="flex flex-none items-center">
      <IconButton title="Undo" aria-label="Undo" :disabled="!editor.canUndo.value" data-testid="production-undo" @click="editor.undo()">
        <ArrowUturnLeftIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Redo" aria-label="Redo" :disabled="!editor.canRedo.value" data-testid="production-redo" @click="editor.redo()">
        <ArrowUturnRightIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
    <div class="flex flex-none items-center">
      <IconButton title="Previous cut" aria-label="Previous cut" :disabled="!state.timeline" @click="editor.jumpCut(-1)">
        <BackwardIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Back one frame" aria-label="Back one frame" :disabled="!state.timeline" @click="editor.stepFrames(-1)">
        <ChevronLeftIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton :title="state.playing ? 'Pause' : 'Play'" :aria-label="state.playing ? 'Pause' : 'Play'" :disabled="!state.timeline" @click="editor.togglePlayback()">
        <PauseIcon v-if="state.playing" class="h-icon-canvas w-icon-canvas" />
        <PlayIcon v-else class="h-icon-canvas w-icon-canvas" />
      </IconButton>
      <IconButton title="Forward one frame" aria-label="Forward one frame" :disabled="!state.timeline" @click="editor.stepFrames(1)">
        <ChevronRightIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Next cut" aria-label="Next cut" :disabled="!state.timeline" @click="editor.jumpCut(1)">
        <ForwardIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
    <!-- Narrow, the clock and the scrubber take a row of their own under the buttons. -->
    <div class="flex min-w-0 flex-1 items-center gap-1" :class="narrow ? 'order-last basis-full' : ''">
    <span class="flex-none whitespace-nowrap px-1 font-mono text-xs tabular-nums text-content-secondary" data-testid="production-time">
      {{ formatClock(state.t, true) }}<span class="text-content-muted"> / {{ formatClock(duration, true) }}</span>
    </span>
    <!-- The scrubber: drag or click to move through the whole video. -->
    <div
      ref="trackRef"
      class="group relative flex h-7 min-w-[96px] flex-1 cursor-pointer touch-none items-center rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11"
      role="slider"
      tabindex="0"
      aria-label="Position"
      :aria-valuemin="0"
      :aria-valuemax="Math.round(duration * 10) / 10"
      :aria-valuenow="Math.round(state.t * 10) / 10"
      :aria-valuetext="formatClock(state.t)"
      @pointerdown="onDown"
    >
      <div class="relative h-1 w-full rounded-full bg-overlay-medium">
        <div class="absolute inset-y-0 left-0 rounded-full bg-content-secondary" :style="{ width: percent + '%' }" />
        <div class="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-content" :style="{ left: percent + '%' }" />
      </div>
    </div>
    </div>
    <div class="flex flex-none items-center" :class="narrow ? 'ml-auto' : ''">
      <IconButton title="Loop" aria-label="Loop" toggle :active="state.loop" :class="state.loop ? '!text-live' : ''" @click="editor.setLoop(!state.loop)">
        <ArrowPathRoundedSquareIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton :title="state.muted ? 'Unmute' : 'Mute'" :aria-label="state.muted ? 'Unmute' : 'Mute'" :class="state.muted ? '' : '!text-live'" @click="editor.setMuted(!state.muted)">
        <SpeakerXMarkIcon v-if="state.muted" class="h-icon-nav w-icon-nav" />
        <SpeakerWaveIcon v-else class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
  </div>
</template>

<script setup lang="ts">
// Play, step and jump; the clock to the hundredth; undo and redo of hand edits.
// The keys for all of these live with the editor (see ProductionStage).
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { BackwardIcon, ForwardIcon, PlayIcon, PauseIcon } from '@heroicons/vue/24/solid'
import {
  ArrowPathRoundedSquareIcon, ArrowUturnLeftIcon, ArrowUturnRightIcon, ChevronLeftIcon, ChevronRightIcon, SpeakerWaveIcon, SpeakerXMarkIcon,
} from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { formatClock } from './timeline'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const state = editor.state
const trackRef = ref<HTMLElement | null>(null)
const rootRef = ref<HTMLElement | null>(null)
const narrow = ref(false)
let observer: ResizeObserver | null = null
onMounted(() => {
  const el = rootRef.value
  if (!el) return
  const measure = () => { narrow.value = el.clientWidth < 520 }
  measure()
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(measure)
    observer.observe(el)
  }
})
onBeforeUnmount(() => observer?.disconnect())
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
</script>
