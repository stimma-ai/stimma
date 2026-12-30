<template>
  <!-- What it looks like on a picture, small: the frame, and the thing in it. -->
  <svg viewBox="0 0 64 36" class="block w-full rounded-media bg-matte text-content" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <template v-if="words">
      <text v-for="(w, i) in words" :key="i" :x="w.x" :y="w.y" :font-size="w.size" :text-anchor="w.start ? 'start' : 'middle'" :font-weight="w.weight || 600" :opacity="w.dim ? 0.6 : 1" fill="currentColor" stroke="none">{{ w.text }}</text>
    </template>
    <path v-if="id === 'title'" d="M27 21h10" stroke-width="1" />
    <path v-else-if="id === 'chapter'" d="M20 21h24" stroke-width="0.75" opacity="0.6" />
    <path v-else-if="id === 'lower-third'" d="M6 22v9" stroke-width="1.75" />
    <rect v-else-if="id === 'end'" x="20" y="21" width="24" height="7.5" rx="3.75" fill="currentColor" stroke="none" opacity="0.25" />
    <template v-else-if="id === 'arrow'"><path d="M16 27C20 15 30 11 44 12" stroke-width="2" /><path d="M39 7.5 45 12l-5 5.5" stroke-width="2" /></template>
    <template v-else-if="id === 'circle'"><path d="M14 18h36" stroke-width="3" opacity="0.25" /><ellipse cx="32" cy="18" rx="12" ry="9" stroke-width="2" /></template>
    <template v-else-if="id === 'highlight'">
      <rect x="21" y="14" width="24" height="8" rx="1" fill="currentColor" stroke="none" opacity="0.3" />
      <path d="M12 10h40M12 18h40M12 26h26" stroke-width="2" opacity="0.6" />
    </template>
    <template v-else-if="id === 'spotlight'"><rect width="64" height="36" fill="currentColor" stroke="none" opacity="0.12" /><ellipse cx="32" cy="18" rx="12" ry="11" fill="currentColor" stroke="none" opacity="0.75" /></template>
    <rect v-else-if="id === 'shape'" x="20" y="9" width="24" height="18" rx="4" fill="currentColor" stroke="none" opacity="0.8" />
    <path v-else-if="id === 'icon'" d="M23 19l6 6 12-14" stroke-width="3" />
    <template v-else-if="id === 'progress'"><path d="M12 18h40" stroke-width="4" opacity="0.25" /><path d="M12 18h24" stroke-width="4" /></template>
  </svg>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{ id: string }>()
interface Words { text: string; x: number; y: number; size: number; weight?: number; dim?: boolean; start?: boolean }
const WORDS: Record<string, Words[]> = {
  text: [{ text: 'Text', x: 32, y: 22, size: 12 }],
  caption: [{ text: 'Caption', x: 32, y: 31, size: 6.5 }],
  title: [{ text: 'Title', x: 32, y: 17, size: 10 }, { text: 'Subtitle', x: 32, y: 28, size: 5.5, dim: true }],
  chapter: [{ text: '01', x: 32, y: 17, size: 12 }, { text: 'Chapter', x: 32, y: 29, size: 6 }],
  'lower-third': [{ text: 'Name', x: 10, y: 26, size: 6.5, start: true }, { text: 'Role', x: 10, y: 31.5, size: 4.5, dim: true, start: true }],
  quote: [{ text: '\u201C', x: 12, y: 24, size: 24, dim: true }, { text: 'Quote', x: 36, y: 19, size: 8 }, { text: '\u2014 Name', x: 36, y: 27, size: 4.5, dim: true }],
  end: [{ text: 'Thanks', x: 32, y: 15, size: 8 }, { text: 'Subscribe', x: 32, y: 26.3, size: 4.5 }],
  counter: [{ text: '100', x: 32, y: 23, size: 14, weight: 700 }],
}
const words = computed(() => WORDS[props.id])
</script>
