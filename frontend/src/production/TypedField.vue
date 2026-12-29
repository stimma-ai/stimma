<template>
  <input :value="text" type="text" @input="onInput" @change="emit('done', text)">
</template>

<script setup lang="ts">
// One line of words among a part's properties, applied as it is typed.
import { useEditor } from './useProductionEditor'
import { useTyped } from './typing'

const props = defineProps<{ /** What it belongs to: another part's words replace what is in the field at once. */ of: string; value: string }>()
const emit = defineEmits<{ update: [value: string]; done: [value: string] }>()
const text = useTyped(useEditor(), () => props.of, () => props.value)
function onInput(e: Event) {
  text.value = (e.target as HTMLInputElement).value
  emit('update', text.value)
}
</script>
