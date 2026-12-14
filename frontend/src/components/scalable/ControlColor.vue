<template>
  <button
    ref="anchor"
    type="button"
    class="flex h-7 items-center gap-2 rounded-md pl-1.5 pr-1 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:h-11 coarse:pr-2"
    :aria-label="`${label}: ${hex}`"
    data-testid="control-color"
    @click="toggle"
  >
    <span class="font-mono text-xs tabular-nums" :class="changed ? 'text-accent-hi' : 'text-content-secondary'">{{ hex }}</span>
    <span class="h-5 w-5 rounded border border-edge-strong" :style="{ background: modelValue }"></span>
  </button>
  <Teleport to="body">
    <template v-if="open">
      <div class="fixed inset-0 z-menu" @click="open = false" @contextmenu.prevent="open = false"></div>
      <div
        ref="panel"
        class="editor-picker fixed z-submenu w-64 rounded-lg border border-edge-subtle bg-surface p-3 shadow-lg"
        :style="style"
        @keydown.escape.stop="open = false"
        @keydown.stop
      >
        <ColorPicker :model-value="rgba" embedded @update:model-value="onPick" />
      </div>
    </template>
  </Teleport>
</template>

<script setup>
// A color control: the hex and its swatch in the row, the editor's own picker
// behind it. Program colors are opaque hex strings.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import ColorPicker from '../../imageEditor/ported/ColorPicker.vue'
import { useLightDismiss } from '../../composables/useLightDismiss'

const props = defineProps({
  modelValue: { type: String, required: true },
  label: { type: String, default: 'Color' },
  changed: { type: Boolean, default: false },
})
const emit = defineEmits(['update:modelValue'])

const anchor = ref(null)
const open = ref(false)
const style = ref({})
const panel = ref(null)

useLightDismiss({
  isOpen: () => open.value,
  inside: () => [panel.value],
  close: () => { open.value = false },
})

// Escape closes the picker and nothing behind it (the slideshow listens too).
function onKey(event) {
  if (event.key !== 'Escape') return
  event.stopPropagation()
  event.preventDefault()
  open.value = false
}
watch(open, (isOpen) => {
  if (isOpen) window.addEventListener('keydown', onKey, true)
  else window.removeEventListener('keydown', onKey, true)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKey, true))

const hex = computed(() => props.modelValue.toUpperCase())
const rgba = computed(() => {
  const m = /^#?([0-9a-f]{6})/i.exec(props.modelValue)
  const n = m ? parseInt(m[1], 16) : 0
  return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255, a: 1 }
})

function toggle() {
  if (open.value) { open.value = false; return }
  const rect = anchor.value.getBoundingClientRect()
  const width = 256
  const height = 380
  const left = Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))
  const below = rect.bottom + 6
  style.value = below + height > window.innerHeight
    ? { left: `${left}px`, bottom: `${window.innerHeight - rect.top + 6}px` }
    : { left: `${left}px`, top: `${below}px` }
  open.value = true
}

function onPick(color) {
  if (!color) return
  const to = v => Math.round(v).toString(16).padStart(2, '0')
  emit('update:modelValue', `#${to(color.r)}${to(color.g)}${to(color.b)}`)
}
</script>
