<template>
  <div ref="rootRef" class="grid min-w-0 grid-cols-[1fr_auto_1fr] items-center gap-1 px-2" data-testid="production-transport">
    <span class="min-w-0 whitespace-nowrap font-mono text-xs tabular-nums text-content" data-testid="production-time">
      {{ formatClock(state.t, true) }}<span v-if="!narrow" class="text-content-muted"> / {{ formatClock(duration, true) }}</span>
    </span>
    <div class="flex flex-none items-center">
      <IconButton title="Previous cut (↑)" aria-label="Previous cut" :disabled="!state.timeline" @click="editor.jumpCut(-1)">
        <BackwardIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton v-if="!narrow" title="Back one frame (←)" aria-label="Back one frame" :disabled="!state.timeline" @click="editor.stepFrames(-1)">
        <ChevronLeftIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton size="lg" class="mx-1 !bg-overlay-light !text-content hover:!bg-overlay-strong" :title="state.playing ? 'Pause (Space)' : 'Play (Space)'" :aria-label="state.playing ? 'Pause' : 'Play'" :disabled="!state.timeline" @click="editor.togglePlayback()">
        <PauseIcon v-if="state.playing" class="h-icon-canvas w-icon-canvas" />
        <PlayIcon v-else class="h-icon-canvas w-icon-canvas" />
      </IconButton>
      <IconButton v-if="!narrow" title="Forward one frame (→)" aria-label="Forward one frame" :disabled="!state.timeline" @click="editor.stepFrames(1)">
        <ChevronRightIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Next cut (↓)" aria-label="Next cut" :disabled="!state.timeline" @click="editor.jumpCut(1)">
        <ForwardIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
    <div class="flex items-center justify-end">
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
// Play, step and jump, with the clock to the hundredth. The ruler is the scrubber.
// The keys for all of these live with the editor (see ProductionStage).
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { BackwardIcon, ForwardIcon, PlayIcon, PauseIcon } from '@heroicons/vue/24/solid'
import {
  ArrowPathRoundedSquareIcon, ChevronLeftIcon, ChevronRightIcon, SpeakerWaveIcon, SpeakerXMarkIcon,
} from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import { formatClock } from './timeline'
import { useEditor } from './useProductionEditor'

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
const duration = computed(() => state.timeline?.duration || 0)
</script>
