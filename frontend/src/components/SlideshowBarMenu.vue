<script setup>
// A picker opened from the slideshow control bar (a rating, the versions):
// hung from its button on desktop, a bottom sheet on the phone.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import Sheet from './ui/Sheet.vue'
import { useAnchoredMenuPosition } from '../composables/useContextMenuPosition'
import { consumeEscape, isTopmostEscapeLayer } from '../utils/escapeLayers'
import { useLightDismiss } from '../composables/useLightDismiss'

const props = defineProps({
  // The button it hangs from, or null when closed.
  anchor: { type: Object, default: null },
  compact: Boolean,
  title: { type: String, default: '' },
})
const emit = defineEmits(['close'])

const open = computed(() => !!props.anchor)
const floating = computed(() => open.value && !props.compact)
const menuRef = ref(null)
const anchorRect = computed(() => props.anchor)
const { menuStyle } = useAnchoredMenuPosition(menuRef, anchorRect, floating, { gap: 6 })

// Escape closes the picker, not the slideshow behind it.
function onKeydown(event) {
  if (event.key !== 'Escape' || event.defaultPrevented || !isTopmostEscapeLayer(menuRef.value)) return
  consumeEscape(event)
  emit('close')
}
watch(floating, value => {
  if (value) window.addEventListener('keydown', onKeydown, true)
  else window.removeEventListener('keydown', onKeydown, true)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown, true))

// The phone's sheet dismisses itself.
useLightDismiss({
  isOpen: () => floating.value,
  inside: () => [menuRef.value],
  close: () => emit('close'),
})
</script>

<template>
  <Sheet v-if="compact" :show="open" :title="title" @close="emit('close')">
    <div class="px-4 pb-3"><slot /></div>
  </Sheet>
  <Teleport v-else to="body">
    <div v-if="open" class="fixed inset-0 z-menu" @mousedown.stop @click="emit('close')">
      <div
        ref="menuRef"
        data-escape-layer
        role="dialog"
        :aria-label="title"
        class="fixed z-menu rounded-lg border border-edge-subtle bg-surface p-1 shadow-lg"
        :style="menuStyle"
        @click.stop
      >
        <slot />
      </div>
    </div>
  </Teleport>
</template>
