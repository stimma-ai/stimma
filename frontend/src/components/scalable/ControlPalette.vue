<template>
  <button
    ref="anchor"
    type="button"
    class="flex h-8 w-full items-center gap-2.5 rounded-md bg-overlay-subtle pl-1.5 pr-2 coarse:h-11 text-left hover:bg-overlay-light focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
    aria-haspopup="listbox"
    :aria-expanded="open"
    data-testid="control-palette"
    @click="toggle"
  >
    <span class="flex h-5 w-24 flex-shrink-0 overflow-hidden rounded">
      <span v-for="spec in specs" :key="spec.name" class="h-full flex-1" :style="{ background: values[spec.name] }"></span>
    </span>
    <span class="min-w-0 flex-1 truncate text-[13px]" :class="changed ? 'text-accent-hi' : 'text-content-secondary'">{{ current?.name || 'Custom' }}</span>
    <ChevronDownIcon class="h-3.5 w-3.5 flex-shrink-0 text-content-tertiary" />
  </button>
  <Teleport to="body">
    <template v-if="open">
      <div class="fixed inset-0 z-menu" @click="open = false" @contextmenu.prevent="open = false"></div>
      <div
        ref="panel"
        class="fixed z-submenu flex w-64 flex-col overflow-hidden rounded-lg border border-edge-subtle bg-surface shadow-lg"
        :style="style"
        role="listbox"
        data-testid="control-palette-menu"
        @keydown.stop
      >
        <div class="min-h-0 flex-1 overflow-y-auto p-1.5 custom-scrollbar">
          <template v-if="palettes.length">
            <div class="px-2 pb-1 pt-2 text-[11px] text-content-tertiary">For this image</div>
            <button
              v-for="row in palettes"
              :key="row.name"
              type="button"
              role="option"
              :aria-selected="row.name === current?.name"
              class="flex h-8 w-full items-center gap-2.5 rounded-md px-2 text-left hover:bg-overlay-subtle coarse:h-11"
              @click="pick(row)"
            >
              <span class="flex h-5 w-24 flex-shrink-0 overflow-hidden rounded">
                <span v-for="spec in specs" :key="spec.name" class="h-full flex-1" :style="{ background: row.colors[spec.name] }"></span>
              </span>
              <span class="min-w-0 flex-1 truncate text-[13px] text-content">{{ row.name }}</span>
              <CheckIcon v-if="row.name === current?.name" class="h-3.5 w-3.5 flex-shrink-0 text-accent-hi" />
            </button>
          </template>
        </div>
        <button
          type="button"
          class="flex h-9 flex-shrink-0 items-center gap-2 coarse:h-11 border-t border-edge-subtle px-3.5 text-left text-[13px] text-content-secondary hover:bg-overlay-subtle hover:text-content"
          data-testid="control-palette-browse"
          @click="browse"
        >
          <Squares2X2Icon class="h-4 w-4" />
          <span class="flex-1">Browse</span>
          <ChevronRightIcon class="h-3.5 w-3.5 text-content-tertiary" />
        </button>
      </div>
    </template>
  </Teleport>
</template>

<script setup>
// The palette of a Scalable Image: every color control at once. The menu holds
// the palettes written for this image; Browse opens the library behind it.
// Single colors stay editable below.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { CheckIcon, ChevronDownIcon, ChevronRightIcon, Squares2X2Icon } from '@heroicons/vue/24/outline'
import { matchPalette } from './palettes'
import { useLightDismiss } from '../../composables/useLightDismiss'

const props = defineProps({
  // The color controls, in the program's order.
  specs: { type: Array, required: true },
  values: { type: Object, required: true },
  // Palettes written for this image: [{ name, colors: { control: hex } }].
  palettes: { type: Array, default: () => [] },
  // A palette picked in the browser, so its name shows here too.
  applied: { type: Object, default: null },
  changed: { type: Boolean, default: false },
})
const emit = defineEmits(['apply', 'browse'])

const anchor = ref(null)
const open = ref(false)
const style = ref({})
const panel = ref(null)

useLightDismiss({
  isOpen: () => open.value,
  inside: () => [panel.value],
  close: () => { open.value = false },
})

const current = computed(() => matchPalette(props.applied?.name ? [...props.palettes, props.applied] : props.palettes, props.specs, props.values))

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

function browse() {
  open.value = false
  emit('browse')
}

function toggle() {
  if (open.value) { open.value = false; return }
  const rect = anchor.value.getBoundingClientRect()
  const width = 256
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))
  const below = window.innerHeight - rect.bottom - 14
  const above = rect.top - 14
  style.value = below >= 280 || below >= above
    ? { left: `${left}px`, top: `${rect.bottom + 6}px`, maxHeight: `${Math.min(440, below)}px` }
    : { left: `${left}px`, bottom: `${window.innerHeight - rect.top + 6}px`, maxHeight: `${Math.min(440, above)}px` }
  open.value = true
}

// The menu stays open: palettes are for trying one after another.
function pick(row) {
  emit('apply', Object.fromEntries(props.specs.filter(spec => row.colors?.[spec.name]).map(spec => [spec.name, row.colors[spec.name]])))
}
</script>
