<template>
  <Teleport to="body">
    <Transition name="menu">
      <div
        ref="menuRef"
        data-escape-layer
        class="custom-scrollbar fixed z-menu max-w-[calc(100vw-16px)] overflow-y-auto rounded-lg border border-edge-subtle bg-surface py-1 shadow-lg"
        :class="tiles ? 'w-[19rem]' : 'w-56'"
        :style="menuStyle"
        data-testid="production-add-menu"
        @click.stop
      >
        <template v-if="!group">
          <button v-if="canPaste" type="button" :class="ROW" @click="pick('paste')"><ClipboardDocumentIcon :class="ICON" /><span class="flex-1">Paste</span><span class="text-[11px] text-content-muted">Ctrl V</span></button>
          <div v-if="canPaste" class="mx-2 my-1 h-px bg-edge-subtle" />
          <button type="button" :class="ROW" @click="pick('clips')"><FilmIcon :class="ICON" /><span class="flex-1">Clips and pictures…</span></button>
          <button type="button" :class="ROW" @click="pick('layer')"><Square3Stack3DIcon :class="ICON" /><span class="flex-1">Picture-in-picture…</span></button>
          <button v-for="g in GROUPS" :key="g.id" type="button" :class="ROW" :data-add-group="g.id" @click="open(g.id)">
            <component :is="g.icon" :class="ICON" /><span class="flex-1">{{ g.label }}</span><ChevronRightIcon class="h-icon-inline w-icon-inline flex-none text-content-muted" />
          </button>
        </template>
        <template v-else>
          <button ref="backRef" type="button" class="flex w-full select-none items-center gap-1.5 px-2 py-2 text-left text-xs font-semibold text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 coarse:min-h-11" aria-label="Back" @click="open(null)">
            <ChevronLeftIcon class="h-icon-inline w-icon-inline flex-none text-content-muted" />{{ GROUPS.find(g => g.id === group)!.label }}
          </button>
          <div v-if="tiles" class="grid grid-cols-3 gap-1 px-1.5 pb-1.5">
            <button v-for="a in tiles" :key="a.id" type="button" class="flex select-none flex-col gap-1.5 rounded-md p-1.5 text-center text-[11px] leading-tight text-content-secondary transition-colors enabled:hover:bg-overlay-subtle enabled:hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 disabled:cursor-not-allowed disabled:opacity-40" :data-add="a.id" :disabled="!!off[a.id]" :title="off[a.id]" @click="pick(a)">
              <AddGlyph :id="a.id" /><span>{{ a.label }}</span>
            </button>
          </div>
          <template v-else>
            <button type="button" :class="ROW" @click="pick('sound')"><FolderOpenIcon :class="ICON" /><span class="flex-1">Choose a sound…</span></button>
            <button type="button" :class="ROW" @click="pick('ask-music')"><SparklesIcon :class="ICON" /><span class="flex-1">Ask for music in chat…</span></button>
          </template>
        </template>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup lang="ts">
// What can be put into a video: five kinds of thing, and behind words, graphics
// and sound what there is of each, by its picture.
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { ChevronLeftIcon, ChevronRightIcon, ClipboardDocumentIcon, FilmIcon, FolderOpenIcon, MusicalNoteIcon, SparklesIcon, Square3Stack3DIcon } from '@heroicons/vue/24/outline'
import { useContextMenuPosition } from '../composables/useContextMenuPosition'
import { useLightDismiss } from '../composables/useLightDismiss'
import { consumeEscape, isTopmostEscapeLayer } from '../utils/escapeLayers'
import AddGlyph from './AddGlyph.vue'
import ShapesIcon from './ShapesIcon.vue'
import TextIcon from './TextIcon.vue'
import { ADD_GRAPHICS, ADD_TEXT, type Addable } from './elements'

const props = defineProps<{
  /** Its lower left corner. */
  x: number
  y: number
  canPaste?: boolean
  /** What cannot be put in now, by its id, and why. */
  off: Record<string, string>
}>()
type Pick = 'paste' | 'clips' | 'layer' | 'sound' | 'ask-music' | Addable
const emit = defineEmits<{ pick: [what: Pick]; close: [] }>()
const ROW = 'flex w-full select-none items-center gap-2.5 px-3 py-2 text-left text-xs text-content-secondary transition-colors hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/60 coarse:min-h-11'
const ICON = 'h-[18px] w-[18px] flex-none'
const GROUPS = [
  { id: 'text', label: 'Text', icon: TextIcon },
  { id: 'graphics', label: 'Graphics', icon: ShapesIcon },
  { id: 'sound', label: 'Music and sound', icon: MusicalNoteIcon },
] as const
type Group = typeof GROUPS[number]['id']
const group = ref<Group | null>(null)
const tiles = computed(() => (group.value === 'text' ? ADD_TEXT : group.value === 'graphics' ? ADD_GRAPHICS : null))

const menuRef = ref<HTMLElement | null>(null)
const backRef = ref<HTMLElement | null>(null)
const { menuStyle } = useContextMenuPosition(menuRef, computed(() => ({ x: props.x, y: props.y, bottomY: props.y })), ref(true))

async function open(next: Group | null) {
  const from = group.value
  group.value = next
  await nextTick()
  const to = next ? backRef.value : menuRef.value?.querySelector<HTMLElement>(`[data-add-group="${from}"]`)
  to?.focus({ preventScroll: true })
}
function pick(what: Pick) {
  emit('close')
  emit('pick', what)
}

useLightDismiss({ isOpen: () => true, inside: () => [menuRef.value], close: () => emit('close') })
function onKey(e: KeyboardEvent) {
  if (e.defaultPrevented || !isTopmostEscapeLayer(menuRef.value)) return
  if (e.key === 'Escape') {
    consumeEscape(e)
    if (group.value) void open(null)
    else emit('close')
  }
}
onMounted(() => document.addEventListener('keydown', onKey))
onUnmounted(() => document.removeEventListener('keydown', onKey))
</script>
