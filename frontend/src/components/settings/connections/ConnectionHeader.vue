<script setup lang="ts">
// A connection page's title row: back, the connection's mark, its name.
import ProviderBrandIcon from '../../models/ProviderBrandIcon.vue'

defineProps<{ title: string; icon?: string }>()
defineEmits<{ back: [] }>()
</script>

<template>
  <div class="mb-5 flex items-center gap-2">
    <button
      type="button"
      class="-ml-2 flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:min-h-11 coarse:min-w-11"
      aria-label="Back"
      data-testid="connection-back"
      @click="$emit('back')"
    >
      <svg class="h-icon-nav w-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M15.75 19.5 8.25 12l7.5-7.5" /></svg>
    </button>
    <ProviderBrandIcon v-if="icon" :provider="icon" size="md" />
    <h4 class="min-w-0 truncate text-[16px] font-semibold text-content">{{ title }}</h4>
  </div>
</template>
