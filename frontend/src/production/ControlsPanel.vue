<template>
  <section v-if="params.length" data-testid="production-controls">
    <div class="space-y-1">
      <div v-for="p in params" :key="p.name" :data-param="p.name">
        <InspectorRow
          v-if="p.kind === 'number'"
          :label="p.label || p.name"
          :value="Number(p.value)"
          :min="p.min ?? 0"
          :max="p.max ?? 1"
          :step="p.step || 0.05"
          :default-value="Number(p.default)"
          :changed="Number(p.value) !== Number(p.default)"
          @update="set(p.name, Math.round($event * 10000) / 10000)"
          @reset="set(p.name, p.default)"
        />
        <InspectorRow v-else-if="p.kind === 'toggle'" :label="p.label || p.name" :changed="p.value !== p.default" @reset="set(p.name, p.default)">
          <Toggle :model-value="p.value === true" :label="p.label || p.name" @update:model-value="set(p.name, $event)" />
        </InspectorRow>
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
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import InspectorRow from './InspectorRow.vue'
import type { Param, ParamOption } from './types'
import { setParam } from './edits'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
/** Each with the value it has by now: the video may not be back from the last change yet. */
const params = computed<Param[]>(() => (editor.state.timeline?.params || []).map(p => ({ ...p, value: editor.paramNow(p.name) ?? p.default })))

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
