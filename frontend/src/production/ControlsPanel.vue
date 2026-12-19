<template>
  <section v-if="params.length" class="space-y-1" data-testid="production-controls">
    <div class="text-xs font-semibold text-content-secondary">Controls</div>
    <div class="divide-y divide-edge-subtle">
      <div v-for="p in params" :key="p.name" class="py-1.5" :data-param="p.name">
        <div v-if="p.kind === 'number'" class="flex items-center justify-between gap-3">
          <span class="min-w-0 truncate text-xs text-content-secondary">{{ p.label || p.name }}</span>
          <ScrubValue
            :model-value="Number(p.value)"
            :min="p.min ?? 0"
            :max="p.max ?? 1"
            :step="p.step || 0.05"
            :label="p.label || p.name"
            :default-value="Number(p.default)"
            :non-default="Number(p.value) !== Number(p.default)"
            @update:model-value="set(p.name, Math.round($event * 10000) / 10000)"
          />
        </div>
        <div v-else-if="p.kind === 'toggle'" class="flex items-center justify-between gap-3">
          <span class="min-w-0 truncate text-xs text-content-secondary">{{ p.label || p.name }}</span>
          <Toggle :model-value="p.value === true" :label="p.label || p.name" @update:model-value="set(p.name, $event)" />
        </div>
        <div v-else-if="p.kind === 'choice'" class="space-y-1.5">
          <span class="block text-xs text-content-secondary">{{ p.label || p.name }}</span>
          <SegmentedControl
            :model-value="indexOf(p, p.value)"
            :options="options(p).map((o, i) => ({ value: i, label: o.label }))"
            :aria-label="p.label || p.name"
            @update:model-value="set(p.name, options(p)[Number($event)]?.value)"
          />
        </div>
        <div v-else-if="p.kind === 'subset'" class="space-y-1.5">
          <span class="block text-xs text-content-secondary">{{ p.label || p.name }}</span>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="(o, i) in options(p)"
              :key="i"
              type="button"
              class="inline-flex h-7 items-center gap-1 rounded-md px-2.5 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11"
              :class="inSubset(p, o.value) ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content'"
              :aria-pressed="inSubset(p, o.value)"
              @click="toggleOption(p, o.value)"
            >
              <CheckIcon v-if="inSubset(p, o.value)" class="h-icon-inline w-icon-inline text-selection" />
              {{ o.label }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { CheckIcon } from '@heroicons/vue/24/outline'
import ScrubValue from '../components/ui/ScrubValue.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import type { Param, ParamOption } from './types'
import { setParam } from './edits'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const params = computed<Param[]>(() => editor.state.timeline?.params || [])

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)

/** Options arrive as `{value, label}` or as `[value, label]` pairs. */
function options(p: Param): ParamOption[] {
  return (p.options || []).map(o => (Array.isArray(o) ? { value: o[0], label: String(o[1] ?? o[0]) } : { value: o.value, label: String(o.label ?? o.value) }))
}
function indexOf(p: Param, value: unknown) {
  return options(p).findIndex(o => same(o.value, value))
}
function inSubset(p: Param, value: unknown) {
  return Array.isArray(p.value) && p.value.some(v => same(v, value))
}
function toggleOption(p: Param, value: unknown) {
  const current = Array.isArray(p.value) ? [...p.value] : []
  const i = current.findIndex(v => same(v, value))
  if (i >= 0) current.splice(i, 1)
  else current.push(value)
  set(p.name, current)
}

function set(name: string, value: unknown) {
  editor.edit(e => setParam(e, name, value))
}
</script>
