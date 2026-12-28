<template>
  <div class="sticky top-0 z-10 flex items-center gap-1 bg-surface py-1.5 pl-3 pr-2">
    <SegmentedControl block class="min-w-0 flex-1" :model-value="tab" :options="tabs" aria-label="Properties" data-testid="production-tabs" @update:model-value="emit('tab', $event as PanelTab)" />
    <IconButton title="Close properties" aria-label="Close properties" data-testid="production-panel-close" @click="emit('close')"><XMarkIcon class="h-icon-nav w-icon-nav" /></IconButton>
  </div>
</template>

<script setup lang="ts">
import { XMarkIcon } from '@heroicons/vue/24/outline'
import IconButton from '../components/ui/IconButton.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import type { PanelTab } from './panelTabs'

defineProps<{ tab: PanelTab; tabs: Array<{ value: PanelTab; label: string; count?: number }> }>()
const emit = defineEmits<{ close: []; tab: [tab: PanelTab] }>()
</script>
