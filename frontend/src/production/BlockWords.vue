<template>
  <span class="pointer-events-none absolute inset-0" data-words>
    <template v-if="!shot">
      <svg v-if="block.wave" class="absolute inset-x-0 bottom-0 top-[15px] w-full" :class="light ? 'text-accent-on/40' : 'text-accent/60'" height="100%" :viewBox="`0 0 ${block.wave.width} 14`" preserveAspectRatio="none" aria-hidden="true"><path :d="block.wave.d" fill="currentColor" /></svg>
      <i v-for="(at, i) in block.ticks" :key="i" class="absolute bottom-0 top-[15px] w-px" :class="light ? 'bg-accent-on/50' : 'bg-content/30'" :style="{ left: at + 'px' }" />
    </template>
    <span v-for="run in block.runs" :key="run.words[0].key" class="absolute top-0 overflow-hidden whitespace-pre text-[11px] font-medium leading-[15px]" :style="{ left: run.x + 'px', maxWidth: run.width + 1 + 'px' }">
      <template v-for="(w, i) in run.words" :key="w.key">{{ i ? ' ' : '' }}<span :data-word="w.key" class="pointer-events-auto cursor-pointer rounded-sm" :class="look(w, i > 0)">{{ w.text }}</span></template>
    </span>
  </span>
</template>

<script setup lang="ts">
// The words of a voice inside its block, each where it is said, over the
// outline of its sound. The first word of a run is bright: it stands exactly at
// its time. The ones behind it, for want of room, are quieter.
import type { PlacedWord } from './words'
import type { WordBlock } from './useWords'

const props = defineProps<{
  block: WordBlock
  /** The word at the playhead. */
  now: string | null
  /** The word a dragged edge is on. */
  on: string | null
  /** Over a bright ground, or a picture. */
  light?: boolean
  /** Over a shot, which draws its own sound. */
  shot?: boolean
}>()
function look(w: PlacedWord, behind: boolean) {
  if (w.key === props.on) return props.shot ? 'bg-selection text-accent-on' : props.light ? 'bg-accent-on text-selection' : 'bg-selection text-accent-on'
  return [
    props.now === w.key ? (props.light ? 'bg-accent-on/20' : props.shot ? 'bg-white/30' : 'bg-content/20') : behind ? 'opacity-70' : '',
    w.sure ? '' : 'underline decoration-dotted underline-offset-2 !opacity-50',
  ]
}
</script>
