<template>
  <div v-if="refs.items.value.length > 0" class="flex flex-wrap items-center gap-1.5 border-b border-edge-subtle px-4 py-2" data-testid="chat-reference-tray">
    <FlowRefChip
      v-for="r in refs.items.value"
      :key="r.refKey"
      :label="r.label"
      :breadcrumb="r.breadcrumb"
      variant="composer"
      :closable="true"
      @close="refs.remove(r.refKey)"
    />
  </div>
</template>

<script setup lang="ts">
// References waiting to go with the next message in a plain chat (a flow's chat has its own
// tray). Nothing at all when there are none.
import { toRef } from 'vue'
import FlowRefChip from '../components/flow/FlowRefChip.vue'
import { useFlowReferences } from '../composables/useFlowReferences'

const props = defineProps<{ chatId: string | number | null }>()
const refs = useFlowReferences(toRef(props, 'chatId'))
</script>
