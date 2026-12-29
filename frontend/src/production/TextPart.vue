<template>
  <div class="space-y-0.5" :data-part="title">
    <div class="flex min-h-8 items-center justify-between gap-2 coarse:min-h-11">
      <span class="text-xs font-semibold text-content">{{ title }}</span>
      <Toggle :model-value="on" :label="title" @update:model-value="emit('toggle', $event)" />
    </div>
    <div v-if="on" class="space-y-0.5 pb-1"><slot /></div>
  </div>
</template>

<script setup lang="ts">
// One part of how words are drawn (outline, shadow, box, glow): on or off, and its settings while on.
import Toggle from '../components/ui/Toggle.vue'

defineProps<{ title: string; on: boolean }>()
const emit = defineEmits<{ toggle: [on: boolean] }>()
</script>
