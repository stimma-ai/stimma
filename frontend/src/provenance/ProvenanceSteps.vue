<template>
  <StepRun
    v-for="(run, i) in runs"
    :key="run.nodes[0].step.id ?? run.nodes[0].step.key"
    :class="i > 0 ? 'mt-5' : ''"
    :run="run"
    :index="index"
    :nested="i > 0"
    :prompt-labels="promptLabels"
    :input-size="inputSize"
  >
    <template #actions="scope"><slot name="actions" v-bind="scope" /></template>
  </StepRun>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import StepRun from './StepRun.vue'
import { buildRuns, indexSteps } from './tree.ts'
import type { ViewStep } from './types.ts'

const props = withDefaults(defineProps<{
  /** Newest first: the item's own step, then everything it came from. */
  steps: ViewStep[]
  /** Label the prompt (cards without a step header need it). */
  promptLabels?: boolean
  inputSize?: 'sm' | 'md'
}>(), {
  promptLabels: false,
  inputSize: 'md',
})

const index = computed(() => indexSteps(props.steps))
const runs = computed(() => buildRuns(props.steps, index.value))
</script>
