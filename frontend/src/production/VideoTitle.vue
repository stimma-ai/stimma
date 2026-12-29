<template>
  <input
    v-if="editing"
    ref="fieldRef"
    v-model="name"
    type="text"
    maxlength="120"
    aria-label="Name of the video"
    class="-mx-1.5 w-56 max-w-full rounded bg-field px-1.5 text-[12.5px] font-semibold leading-5 text-content focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
    data-testid="production-title-field"
    @keydown.enter.prevent="save"
    @keydown.esc.stop.prevent="editing = false"
    @blur="save"
  />
  <button
    v-else
    type="button"
    class="-mx-1.5 block max-w-[calc(100%+0.75rem)] truncate rounded px-1.5 text-left text-[12.5px] font-semibold leading-5 transition-colors duration-150 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
    :class="shown ? 'text-content' : 'text-content-tertiary'"
    title="Rename"
    data-testid="production-title"
    @click="start"
  >{{ shown || 'Name this video' }}</button>
</template>

<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { reportActionError } from '../composables/useToasts'
import { renameVideo } from './api'

const props = defineProps<{ assetId: number; title?: string | null }>()
defineExpose({ /** As it is typed, before it is stored. */ name: () => (editing.value ? name.value.trim() : shown.value) })
const editing = ref(false)
const name = ref('')
const shown = ref(props.title || '')
const fieldRef = ref<HTMLInputElement | null>(null)
watch(() => [props.assetId, props.title] as const, () => { shown.value = props.title || ''; editing.value = false })

async function start() {
  name.value = shown.value
  editing.value = true
  await nextTick()
  fieldRef.value?.select()
}
async function save() {
  if (!editing.value) return
  editing.value = false
  const next = name.value.trim()
  const before = shown.value
  if (next === before) return
  shown.value = next
  try { await renameVideo(props.assetId, next) } catch (error) {
    shown.value = before
    reportActionError("Couldn't rename the video.", error)
  }
}
</script>
