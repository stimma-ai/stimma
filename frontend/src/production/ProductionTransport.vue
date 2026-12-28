<template>
  <div class="min-w-0">
  <!-- Without the strip there is no ruler, so the player has a scrubber. -->
  <input
    v-if="scrubber"
    type="range"
    min="0"
    :max="duration || 1"
    step="any"
    :value="state.t"
    aria-label="Position"
    :aria-valuetext="formatClock(state.t)"
    data-testid="production-scrubber"
    class="mx-3 my-1 block h-1 w-[calc(100%-1.5rem)] cursor-pointer appearance-none rounded-full bg-overlay-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 [&::-moz-range-thumb]:h-3.5 [&::-moz-range-thumb]:w-3.5 [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-0 [&::-moz-range-thumb]:bg-content [&::-webkit-slider-thumb]:h-3.5 [&::-webkit-slider-thumb]:w-3.5 [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full [&::-webkit-slider-thumb]:bg-content"
    @input="editor.seek(Number(($event.target as HTMLInputElement).value))"
  >
  <div ref="rootRef" class="grid min-w-0 grid-cols-[1fr_auto_1fr] items-center gap-1 px-2" data-testid="production-transport">
    <span class="min-w-0 whitespace-nowrap font-mono text-xs tabular-nums text-content" data-testid="production-time">
      {{ formatClock(state.t, true) }}<span v-if="!narrow" class="text-content-muted"> / {{ formatClock(duration, true) }}</span>
    </span>
    <div class="flex flex-none items-center gap-1">
      <IconButton class="!h-10 !w-10 !text-content coarse:!h-11 coarse:!w-11" title="Go to the start (Home)" aria-label="Go to the start" :disabled="!state.timeline" @click="editor.goTo(0)">
        <svg viewBox="0 0 24 24" fill="currentColor" class="h-6 w-6" aria-hidden="true"><path d="M5 5.5a1 1 0 0 1 2 0v13a1 1 0 0 1-2 0zM19 6.6v10.8a1 1 0 0 1-1.53.85L9 12.85a1 1 0 0 1 0-1.7l8.47-5.4A1 1 0 0 1 19 6.6z" /></svg>
      </IconButton>
      <IconButton v-if="!narrow" class="!h-10 !w-10 !text-content coarse:!h-11 coarse:!w-11" title="Previous shot (↑)" aria-label="Previous shot" :disabled="!state.timeline" @click="editor.jumpCut(-1)">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" class="h-6 w-6" aria-hidden="true"><path d="M7.5 6v12M16.5 6l-6 6 6 6" /></svg>
      </IconButton>
      <IconButton class="!h-11 !w-11 !rounded-full !bg-overlay-strong !text-content hover:!bg-surface-active" :title="state.playing ? 'Pause (Space)' : 'Play (Space)'" :aria-label="state.playing ? 'Pause' : 'Play'" :disabled="!state.timeline" @click="editor.togglePlayback()">
        <PauseIcon v-if="state.playing" class="h-6 w-6" />
        <PlayIcon v-else class="h-6 w-6" />
      </IconButton>
      <IconButton v-if="!narrow" class="!h-10 !w-10 !text-content coarse:!h-11 coarse:!w-11" title="Next shot (↓)" aria-label="Next shot" :disabled="!state.timeline" @click="editor.jumpCut(1)">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" class="h-6 w-6" aria-hidden="true"><path d="M16.5 6v12M7.5 6l6 6-6 6" /></svg>
      </IconButton>
      <IconButton class="!h-10 !w-10 !text-content coarse:!h-11 coarse:!w-11" title="Go to the end (End)" aria-label="Go to the end" :disabled="!state.timeline" @click="editor.goTo(Infinity)">
        <svg viewBox="0 0 24 24" fill="currentColor" class="h-6 w-6" aria-hidden="true"><path d="M17 5.5a1 1 0 0 1 2 0v13a1 1 0 0 1-2 0zM5 6.6v10.8a1 1 0 0 0 1.53.85L15 12.85a1 1 0 0 0 0-1.7L6.53 5.75A1 1 0 0 0 5 6.6z" /></svg>
      </IconButton>
    </div>
    <div class="flex items-center justify-end">
      <IconButton title="Loop" aria-label="Loop" toggle :active="looping" :class="looping ? '!text-live' : ''" @click="editor.setLoop(!looping)">
        <ArrowPathRoundedSquareIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton :title="state.muted ? 'Unmute' : 'Mute'" :aria-label="state.muted ? 'Unmute' : 'Mute'" :class="state.muted ? '' : '!text-live'" @click="editor.setMuted(!state.muted)">
        <SpeakerXMarkIcon v-if="state.muted" class="h-icon-nav w-icon-nav" />
        <SpeakerWaveIcon v-else class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
  </div>
  </div>
</template>

<script setup lang="ts">
// Play, and the ways to the start, the end and the shots between; single frames are the arrow keys.
// The clock reads to the hundredth. The ruler is the scrubber.
// The keys for all of these live with the editor (see ProductionStage).
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { PlayIcon, PauseIcon } from '@heroicons/vue/24/solid'
import {
  ArrowPathRoundedSquareIcon, SpeakerWaveIcon, SpeakerXMarkIcon,
} from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { formatClock } from './timeline'
import { useEditor } from './useProductionEditor'

defineProps<{ scrubber?: boolean }>()
const editor = useEditor()
const state = editor.state
const rootRef = ref<HTMLElement | null>(null)
const narrow = ref(false)
let observer: ResizeObserver | null = null
onMounted(() => {
  const el = rootRef.value
  if (!el) return
  const measure = () => { narrow.value = el.clientWidth < 440 }
  measure()
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(measure)
    observer.observe(el)
  }
})
onBeforeUnmount(() => observer?.disconnect())
/** All of it, or the parts picked for it. */
const looping = computed(() => state.loop || !!editor.loopRange.value)
const duration = computed(() => state.timeline?.duration || 0)
</script>
