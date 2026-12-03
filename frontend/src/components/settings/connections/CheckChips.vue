<script setup lang="ts">
// The model check's five results as chips, the same chips ProviderModelSetup
// shows. While a check runs, the unfinished ones spin.
import Spinner from '../../ui/Spinner.vue'

const props = defineProps<{
  results: Record<string, { passed?: boolean; elapsed_ms?: number; error?: string; detail?: string } | undefined>
  testing?: boolean
}>()

const CHECKS: [string, string][] = [['text', 'Text'], ['tools', 'Tools'], ['vision', 'Vision'], ['thinking', 'Thinking'], ['context', 'Context']]

function elapsed(key: string) {
  const ms = props.results[key]?.elapsed_ms
  if (!ms) return ''
  return ms > 999 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`
}
function chipClass(key: string) {
  const result = props.results[key]
  if (!result) return 'bg-accent/10 text-accent-hi'
  return result.passed ? 'bg-green-500/10 text-green-500' : 'bg-red-500/10 text-red-400'
}
</script>

<template>
  <div class="flex flex-wrap gap-1.5" data-testid="check-chips">
    <span
      v-for="[key, label] in CHECKS"
      :key="key"
      class="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-[11px]"
      :class="chipClass(key)"
      :title="results[key]?.error || results[key]?.detail || ''"
    >
      <Spinner v-if="testing && !results[key]" size="sm" hue="border-t-blue-300" />
      <span v-else>{{ results[key]?.passed ? '✓' : '×' }}</span>
      <span>{{ label }}</span>
      <span v-if="elapsed(key)" class="font-mono tabular-nums text-content-muted">· {{ elapsed(key) }}</span>
    </span>
  </div>
</template>
