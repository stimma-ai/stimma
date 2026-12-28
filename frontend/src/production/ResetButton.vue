<template>
  <!-- Its room is kept while there is nothing to reset, so rows never shift. -->
  <button
    type="button"
    class="flex h-5 w-5 flex-none items-center justify-center rounded text-content-tertiary transition-colors duration-150 hover:bg-overlay-medium hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11 coarse:w-8"
    :class="shown ? '' : 'invisible'"
    :title="`Back to the original ${what.toLowerCase()}`"
    :aria-label="`Back to the original ${what.toLowerCase()}`"
    @click="emit('reset')"
  >
    <ArrowUturnLeftIcon class="h-3 w-3" />
  </button>
</template>

<script setup lang="ts">
import { ArrowUturnLeftIcon } from '@heroicons/vue/24/outline'

defineProps<{ shown: boolean; what: string }>()
const emit = defineEmits<{ reset: [] }>()
</script>
