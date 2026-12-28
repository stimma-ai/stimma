<template>
  <div class="flex min-w-0 gap-1.5" :class="inline ? 'items-center' : 'flex-col'" data-testid="production-spoken">
    <textarea
      v-model="words"
      :rows="inline ? 1 : 2"
      aria-label="Spoken words"
      title="What is said. Change it to have the line said again."
      class="custom-scrollbar min-w-0 rounded-md bg-field text-content focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
      :class="inline ? '!h-auto max-h-[3.25rem] min-h-9 flex-1 resize-none px-2.5 py-2 text-[13px] leading-5 [field-sizing:content]' : 'w-full resize-y px-2.5 py-2 text-sm'"
      @keydown.enter.exact.prevent="ask"
    />
    <Button v-if="changed" variant="primary" size="sm" class="flex-none" data-testid="production-say-again" @click="ask">Say it again</Button>
  </div>
</template>

<script setup lang="ts">
// The words of a spoken line. Changed, the agent is asked to record it again:
// the request goes into the next message, ready to send.
import { computed, ref, watch } from 'vue'
import Button from '../components/ui/Button.vue'
import type { AudioItem } from './types'
import { itemLabel } from './timeline'

const props = defineProps<{ item: AudioItem; inline?: boolean }>()
const emit = defineEmits<{ ask: [text: string] }>()
const words = ref('')
watch(() => [props.item.id, itemLabel(props.item)] as const, () => { words.value = itemLabel(props.item) }, { immediate: true })
const changed = computed(() => !!words.value.trim() && words.value.trim() !== itemLabel(props.item).trim())
function ask() {
  if (changed.value) emit('ask', `Record this line again in the same voice, and use it in place of the old one: "${words.value.trim()}"`)
}
</script>
