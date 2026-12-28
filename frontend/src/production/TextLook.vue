<template>
  <div class="space-y-3" data-testid="production-look">
    <div class="space-y-1.5">
      <div class="flex min-h-6 items-center justify-between text-xs font-semibold text-content">
        <span>Look</span>
        <ResetButton :shown="changed" what="Look" @reset="reset" />
      </div>
      <SegmentedControl block :model-value="item.look || 'shadow'" :options="LOOKS" aria-label="Look" @update:model-value="set('look', $event as TextItem['look'])" />
    </div>
    <div class="grid grid-cols-3 gap-1.5" role="group" aria-label="Font">
      <button
        v-for="f in FONTS"
        :key="f.value"
        type="button"
        class="h-7 truncate rounded-md px-2 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11"
        :class="font === f.value ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content'"
        :aria-pressed="font === f.value"
        :data-font="f.value"
        @click="set('font', f.value)"
      >{{ f.label }}</button>
    </div>
    <div class="flex flex-wrap items-center gap-1.5" role="group" aria-label="Color">
      <button
        v-for="c in COLORS"
        :key="c.value"
        type="button"
        class="h-6 w-6 rounded-full border border-edge-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9 coarse:w-9"
        :class="color === c.value ? 'outline outline-2 outline-offset-2 outline-selection' : ''"
        :style="{ backgroundColor: c.value }"
        :title="c.label"
        :aria-label="c.label"
        :aria-pressed="color === c.value"
        @click="set('color', c.value)"
      />
      <label class="relative flex h-6 w-6 cursor-pointer items-center justify-center rounded-full bg-overlay-light text-content-secondary hover:text-content coarse:h-9 coarse:w-9" title="Another color">
        <EyeDropperIcon class="h-icon-inline w-icon-inline" />
        <input type="color" class="absolute inset-0 cursor-pointer opacity-0" aria-label="Another color" :value="color.toLowerCase()" @input="set('color', ($event.target as HTMLInputElement).value.toUpperCase())">
      </label>
    </div>
  </div>
</template>

<script setup lang="ts">
// How the words of a text item are drawn: what sets them off from the picture, their font and their color.
import { computed } from 'vue'
import { EyeDropperIcon } from '@heroicons/vue/24/outline'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import ResetButton from './ResetButton.vue'
import type { Override, TextItem } from './types'
import { itemChanges } from './timeline'
import { setOverride, undoOverride } from './edits'
import { useEditor } from './useProductionEditor'

const props = defineProps<{ item: TextItem }>()
const editor = useEditor()
const LOOKS = [
  { value: 'shadow', label: 'Plain' },
  { value: 'box', label: 'Box' },
  { value: 'outline', label: 'Outline' },
]
const FONTS = [
  { value: 'LiberationSans-Bold', label: 'Sans' },
  { value: 'LiberationSerif-Bold', label: 'Serif' },
  { value: 'LiberationMono-Bold', label: 'Mono' },
  { value: 'Bangers-Regular', label: 'Comic' },
  { value: 'PatrickHand-Regular', label: 'Hand' },
  { value: 'Jua-Regular', label: 'Round' },
]
const COLORS = [
  { value: '#FFFFFF', label: 'White' },
  { value: '#111114', label: 'Black' },
  { value: '#FFE14D', label: 'Yellow' },
  { value: '#FF6B57', label: 'Coral' },
  { value: '#7CE0C3', label: 'Mint' },
  { value: '#8FB8FF', label: 'Sky' },
]
const font = computed(() => props.item.font || 'LiberationSans-Bold')
const color = computed(() => (props.item.color || '#FFFFFF').toUpperCase())
const changed = computed(() => itemChanges(props.item).some(c => c.name === 'look'))
function set<K extends 'look' | 'font' | 'color'>(key: K, value: Override[K]) {
  const ids = editor.selectedItems.value.map(i => i.id)
  editor.edit(e => ids.reduce((next, id) => setOverride(next, id, key, value), e), { group: `${ids.join()}:${key}`, reveal: ids.length > 1 ? null : props.item.id })
}
function reset() {
  const ids = editor.selectedItems.value.map(i => i.id)
  editor.edit(e => ids.reduce((next, id) => undoOverride(next, id, ['look', 'font', 'color']), e))
}
</script>
