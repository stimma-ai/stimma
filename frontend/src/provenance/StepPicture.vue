<template>
  <!-- One picture in the history: click to view it, drag or right-click it
       where the host's thumbnail allows. -->
  <Tip :text="label">
    <button
      type="button"
      class="relative block flex-shrink-0 rounded-media overflow-hidden bg-matte p-0 border-none cursor-pointer transition-shadow hover:ring-1 hover:ring-accent/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:cursor-default disabled:hover:ring-0"
      :class="small ? 'w-10 h-10' : 'w-12 h-12'"
      :disabled="!canOpen"
      :aria-label="label"
      data-testid="provenance-picture"
      @click="host.openInput?.(picture)"
    >
      <span v-if="picture.deleted" class="flex h-full w-full items-center justify-center bg-surface-raised text-[10px] text-content-tertiary">Deleted</span>
      <component :is="host.thumbnail" v-else :thumb-ref="picture.preview || picture.thumb" :fallback-ref="picture.preview ? picture.thumb : null" :alt="label" :size="96" cover />
    </button>
  </Tip>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import Tip from './Tip.vue'
import { useProvenanceHost } from './host.ts'
import type { ViewInput } from './types.ts'

const props = defineProps<{ picture: ViewInput; label: string; small?: boolean }>()
const host = useProvenanceHost()
const canOpen = computed(() => !!host.openInput && !props.picture.deleted && (host.canOpenInput?.(props.picture) ?? true))
</script>
