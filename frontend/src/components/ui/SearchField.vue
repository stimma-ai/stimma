<script setup lang="ts">
// The one search/filter field (DESIGN.md §2). Fill-only (§1.4): a faint fill,
// no outline at rest, an accent border once the person is typing in it.
// `focusQuietly()` is for focus that happens on page load: the field takes
// focus so typing works at once, but draws no accent border until the person
// interacts (key, click) or focuses it themselves.
import { ref } from 'vue'
import { MagnifyingGlassIcon, XMarkIcon } from '@heroicons/vue/24/outline'

defineProps<{
  modelValue: string
  placeholder: string
  ariaLabel?: string
  /** A clear (×) button at the right once there's text. */
  clearable?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: string]
  escape: []
}>()

const inputRef = ref<HTMLInputElement | null>(null)
const quiet = ref(false)

function focus() {
  quiet.value = false
  inputRef.value?.focus()
}

function focusQuietly() {
  quiet.value = true
  inputRef.value?.focus()
}

function blur() {
  inputRef.value?.blur()
}

defineExpose({ focus, focusQuietly, blur })

function onInput(event: Event) {
  quiet.value = false
  emit('update:modelValue', (event.target as HTMLInputElement).value)
}

function onKeydown(event: KeyboardEvent) {
  quiet.value = false
  if (event.key === 'Escape') emit('escape')
}
</script>

<template>
  <div class="relative">
    <MagnifyingGlassIcon class="pointer-events-none absolute left-3 top-1/2 h-icon-nav w-icon-nav -translate-y-1/2 text-content-muted" aria-hidden="true" />
    <input
      v-no-autocorrect
      ref="inputRef"
      :value="modelValue"
      type="text"
      :placeholder="placeholder"
      :aria-label="ariaLabel || placeholder"
      class="w-full h-control rounded-md border border-transparent bg-field pl-9 text-ctl text-content placeholder:text-content-muted focus:outline-none coarse:min-h-11"
      :class="[quiet ? '' : 'focus:border-accent', clearable && modelValue ? 'pr-9 coarse:pr-11' : 'pr-3']"
      @input="onInput"
      @keydown="onKeydown"
      @pointerdown="quiet = false"
      @blur="quiet = false"
    />
    <button
      v-if="clearable && modelValue"
      type="button"
      class="absolute right-1 top-1/2 -translate-y-1/2 w-7 h-7 coarse:w-11 coarse:h-11 coarse:right-0 flex items-center justify-center rounded-md text-content-muted hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
      aria-label="Clear"
      title="Clear"
      @click="emit('update:modelValue', ''); inputRef?.focus()"
    >
      <XMarkIcon class="h-icon-inline w-icon-inline" aria-hidden="true" />
    </button>
  </div>
</template>
