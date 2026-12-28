<template>
  <textarea
    ref="fieldRef"
    v-model="words"
    :rows="inline ? 1 : 3"
    aria-label="Words"
    class="bg-field text-content placeholder:text-content-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
    :class="inline ? 'custom-scrollbar h-9 min-w-0 resize-none rounded-md px-2.5 py-2 text-[13px] leading-5 [field-sizing:content] max-h-[3.25rem] min-h-9 !h-auto' : 'w-full resize-y rounded-md px-2.5 py-2 text-sm'"
    data-testid="production-words"
    @input="onWords"
    @keydown.enter="onEnter"
  />
</template>

<script setup lang="ts">
// The words of a text item, applied to the picture as they are typed. In the
// bar it is one line that grows to two; Enter finishes, Shift+Enter breaks a line.
import { onBeforeUnmount, ref, watch } from 'vue'
import type { TextItem } from './types'
import { setOverride } from './edits'
import { useEditor } from './useProductionEditor'

const props = defineProps<{ item: TextItem; inline?: boolean }>()
const editor = useEditor()
const fieldRef = ref<HTMLTextAreaElement | null>(null)
const words = ref(props.item.text)
let timer: ReturnType<typeof setTimeout> | null = null
let apply: (() => void) | null = null
function flush() {
  if (timer) clearTimeout(timer)
  timer = null
  const change = apply
  apply = null
  change?.()
}
watch(() => props.item.id, flush)
watch(() => [props.item.id, props.item.text] as const, () => {
  // Typing in progress keeps its own words until they are applied.
  if (!timer) words.value = props.item.text
})
function onWords() {
  const i = props.item
  const value = words.value
  const program = typeof i.base?.text === 'string' ? i.base.text : null
  apply = () => editor.edit(e => setOverride(e, i.id, 'text', value === program ? undefined : value), { group: `${i.id}:text` })
  if (timer) clearTimeout(timer)
  timer = setTimeout(flush, 300)
}
function onEnter(e: KeyboardEvent) {
  if (!props.inline || e.shiftKey || e.isComposing) return
  e.preventDefault()
  flush()
  fieldRef.value?.blur()
}
onBeforeUnmount(flush)
</script>
