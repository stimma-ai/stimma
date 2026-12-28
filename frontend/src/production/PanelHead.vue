<template>
  <div class="sticky top-0 z-10 flex items-center justify-between bg-surface py-1.5 pl-4 pr-2">
    <span class="text-xs font-semibold text-content-secondary">Properties</span>
    <IconButton title="Close properties" aria-label="Close properties" data-testid="production-panel-close" @click="emit('close')"><XMarkIcon class="h-icon-nav w-icon-nav" /></IconButton>
  </div>
</template>

<script setup lang="ts">
import { XMarkIcon } from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'

const emit = defineEmits<{ close: [] }>()
</script>
