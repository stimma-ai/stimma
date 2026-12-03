<script setup>
// A button the host adds to the slideshow control bar (its `context` slot):
// the bar's own look on desktop, on the matte or the dark glass; a 44px touch
// target in the phone's bottom bar. `on` is a set state in the accent.
import { computed } from 'vue'

const props = defineProps({
  title: { type: String, required: true },
  compact: Boolean,
  matte: Boolean,
  on: Boolean,
  // A color of its own (the auto-trash clock's amber), instead of the bar's.
  tone: { type: String, default: '' },
})
const emit = defineEmits(['click'])

// The accent on the matte and the phone; on the dark glass the dark theme's
// accent, whatever the app theme.
const toneClass = computed(() => {
  if (props.tone) return props.tone
  if (props.on) return (props.matte || props.compact) ? 'text-accent-hi' : 'text-[rgb(47_208_187)]'
  return props.compact ? 'text-content-tertiary hover:text-content' : 'text-[color:var(--bar-fg)] hover:text-[color:var(--bar-hover-fg)]'
})
</script>

<template>
  <button
    type="button"
    :class="[
      'flex shrink-0 items-center justify-center gap-1 rounded-md border-none bg-transparent cursor-pointer transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
      compact ? 'h-11 min-w-11 px-1.5' : 'p-1.5 hover:bg-[color:var(--bar-hover-bg)]',
      toneClass,
    ]"
    :title="title"
    :aria-label="title"
    @mousedown.stop
    @click.stop="emit('click', $event)"
  >
    <slot />
  </button>
</template>
