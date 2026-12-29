<template>
  <div class="flex flex-wrap items-center gap-1.5" role="group" :aria-label="ariaLabel">
    <button
      v-if="auto"
      type="button"
      class="h-6 rounded-full px-2 text-[11px] transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9"
      :class="paint === 'auto' ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content'"
      title="Whatever stands out from the words"
      :aria-pressed="paint === 'auto'"
      @click="emit('update', 'auto')"
    >Auto</button>
    <button
      v-for="c in COLORS"
      :key="c.value"
      type="button"
      :class="[swatch, sameColor(c.value) ? 'outline outline-2 outline-offset-2 outline-selection' : '']"
      :style="{ backgroundColor: c.value }"
      :title="c.label"
      :aria-label="c.label"
      :aria-pressed="sameColor(c.value)"
      @click="emit('update', c.value)"
    />
    <label :class="[swatch, 'relative flex cursor-pointer items-center justify-center bg-overlay-light text-content-secondary hover:text-content']" title="Another color">
      <EyeDropperIcon class="h-icon-inline w-icon-inline" />
      <input type="color" class="absolute inset-0 cursor-pointer opacity-0" aria-label="Another color" :value="solid.toLowerCase()" @input="emit('update', ($event.target as HTMLInputElement).value.toUpperCase())">
    </label>
    <template v-if="gradients && !small">
      <span class="w-full" />
      <button
        v-for="g in GRADIENTS"
        :key="g.id"
        type="button"
        :class="[swatch, sameGradient(g.colors) ? 'outline outline-2 outline-offset-2 outline-selection' : '']"
        :style="{ backgroundImage: `linear-gradient(90deg, ${g.colors.join(', ')})` }"
        :title="g.name"
        :aria-label="g.name"
        :aria-pressed="sameGradient(g.colors)"
        @click="emit('update', { colors: [...g.colors], direction: direction })"
      />
      <SegmentedControl v-if="isGradient" class="mt-0.5" :model-value="direction" :options="DIRECTIONS" aria-label="Which way the colors run" @update:model-value="emit('update', { colors: gradientColors, direction: $event as any })" />
    </template>
  </div>
</template>

<script setup lang="ts">
// A color or a gradient for words, their outline or their box. The colors are
// the editor's own few; the gradients are the image editor's, by its names.
import { computed } from 'vue'
import { EyeDropperIcon } from '@heroicons/vue/24/outline'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import { GRADIENT_PRESETS } from '../imageEditor/ported/shapeTypes'
import type { Paint } from './types'

const props = withDefaults(defineProps<{ paint: Paint | 'auto'; gradients?: boolean; auto?: boolean; small?: boolean; ariaLabel?: string }>(),
  { gradients: false, auto: false, small: false, ariaLabel: 'Color' })
const emit = defineEmits<{ update: [paint: Paint | 'auto'] }>()

const COLORS = [
  { value: '#FFFFFF', label: 'White' },
  { value: '#111114', label: 'Black' },
  { value: '#FFE14D', label: 'Yellow' },
  { value: '#FF6B57', label: 'Coral' },
  { value: '#7CE0C3', label: 'Mint' },
  { value: '#8FB8FF', label: 'Sky' },
]
const GRADIENTS = GRADIENT_PRESETS.map(g => ({ id: g.id, name: g.name, colors: g.colors.map(c => c.toUpperCase()) }))
const DIRECTIONS = [{ value: 'horizontal', label: 'Across' }, { value: 'vertical', label: 'Down' }, { value: 'diagonal', label: 'Corner' }]
const swatch = computed(() => props.small
  ? 'h-5 w-5 flex-none rounded-full border border-edge-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9 coarse:w-9'
  : 'h-6 w-6 flex-none rounded-full border border-edge-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9 coarse:w-9')

const isGradient = computed(() => typeof props.paint === 'object' && !!props.paint)
const gradientColors = computed(() => (typeof props.paint === 'object' ? props.paint.colors : []))
const direction = computed(() => (typeof props.paint === 'object' ? props.paint.direction : 'horizontal'))
const solid = computed(() => (typeof props.paint === 'string' && props.paint !== 'auto' ? props.paint : typeof props.paint === 'object' ? props.paint.colors[0] : '#FFFFFF'))
const sameColor = (c: string) => typeof props.paint === 'string' && props.paint.toUpperCase() === c
const sameGradient = (colors: string[]) => typeof props.paint === 'object' && props.paint.colors.join() === colors.join()
</script>
