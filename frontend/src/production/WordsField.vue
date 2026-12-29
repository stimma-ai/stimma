<template>
  <textarea
    ref="fieldRef"
    :value="words"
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
import { ref } from 'vue'
import type { TextItem } from './types'
import { setOverride } from './edits'
import { useEditor } from './useProductionEditor'
import { useTyped } from './typing'

const props = defineProps<{ item: TextItem; inline?: boolean }>()
const editor = useEditor()
const fieldRef = ref<HTMLTextAreaElement | null>(null)
const words = useTyped(editor, () => props.item.id, () => {
  const typed = editor.state.draft.overrides[props.item.id]?.text
  return typeof typed === 'string' ? typed : props.item.text
})
function onWords(e: Event) {
  const i = props.item
  const value = (e.target as HTMLTextAreaElement).value
  words.value = value
  const program = typeof i.base?.text === 'string' ? i.base.text : null
  // The program's own words are no change by hand.
  editor.edit(next => setOverride(next, i.id, 'text', value === program ? null : value), { group: `${i.id}:text`, typing: true })
}
function onEnter(e: KeyboardEvent) {
  if (!props.inline || e.shiftKey || e.isComposing) return
  e.preventDefault()
  fieldRef.value?.blur()
}
</script>
