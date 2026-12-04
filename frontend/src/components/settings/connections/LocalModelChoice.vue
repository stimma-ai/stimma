<script setup lang="ts">
// "Which model do you want to use?" for a server with several models. One
// pick; it's tested in the server's row. A model already in use or one that
// failed this session can't be picked again.
import { computed } from 'vue'
import { useLocalModels, type ServedModel } from '../../../composables/useLocalModels'

const props = defineProps<{ providerId: string; models: ServedModel[] }>()
const emit = defineEmits<{ pick: [model: ServedModel]; cancel: [] }>()

const { providerById, failureFor } = useLocalModels()

const rows = computed(() => {
  const saved = providerById(props.providerId)?.models || []
  return props.models.map(model => {
    const kept = saved.find(item => item.model_id === model.id)
    const inUse = Boolean(kept?.enabled && kept.last_test_passed)
    const failed = !inUse && Boolean(failureFor(props.providerId, model.id) || kept?.last_test_passed === false)
    return { model, inUse, failed }
  })
})
</script>

<template>
  <div data-testid="local-model-choice">
    <div class="flex items-center text-[13px]">
      <span class="flex-1 text-content">Which model do you want to use?</span>
      <button type="button" class="text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="emit('cancel')">Cancel</button>
    </div>
    <div class="mt-2 space-y-0.5">
      <button
        v-for="row in rows"
        :key="row.model.id"
        type="button"
        :disabled="row.inUse || row.failed"
        :data-testid="`local-choice-${row.model.id}`"
        class="flex w-full items-center gap-3 rounded-md px-3 py-2 text-left text-[13px] transition-colors duration-150 enabled:hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60 disabled:cursor-default coarse:min-h-11"
        @click="emit('pick', row.model)"
      >
        <span class="min-w-0 flex-1 truncate" :class="row.inUse || row.failed ? 'text-content-tertiary' : 'text-content'">{{ row.model.name || row.model.id }}</span>
        <span v-if="row.inUse" class="text-xs text-content-tertiary">In use</span>
        <span v-else-if="row.failed" class="text-xs text-content-muted">Not compatible</span>
        <svg v-else class="h-3.5 w-3.5 shrink-0 text-content-muted" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="m9 5 7 7-7 7" /></svg>
      </button>
    </div>
  </div>
</template>
