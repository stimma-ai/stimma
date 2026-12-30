<template>
  <button
    v-for="action in actions"
    :key="action.label"
    type="button"
    class="flex-shrink-0 bg-transparent border-none p-0 cursor-pointer text-[10px] text-content-secondary hover:text-content transition-colors duration-150"
    @click="action.run()"
  >{{ action.label }}</button>
</template>

<script setup lang="ts">
// The host's text links for a picture. View is left out: the picture is it.
import { computed } from 'vue'
import { useProvenanceHost } from './host.ts'
import type { ViewInput } from './types.ts'

const props = defineProps<{ picture: ViewInput }>()
const host = useProvenanceHost()
const actions = computed(() => (host.inputActions?.(props.picture) ?? []).filter(action => action.label !== 'View'))
</script>
