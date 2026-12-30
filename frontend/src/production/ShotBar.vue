<template>
  <!-- The selected part in one line over the strip, for when the panel is closed. -->
  <div class="flex h-14 min-w-0 items-center gap-2.5 px-3" data-testid="production-bar">
    <template v-if="it">
      <span class="flex h-8 w-8 flex-none items-center justify-center rounded-md bg-selection text-accent-on">
        <component :is="kind.icon" class="h-icon-nav w-icon-nav" />
      </span>
      <div v-if="!(it.kind === 'text' || (it.kind === 'audio' && isSpoken(it))) || narrow || many" class="min-w-0 max-w-[9rem]" :class="narrow ? 'flex-1' : 'flex-none'">
        <div class="truncate text-[13px] font-semibold leading-tight text-content" :title="many || itemLabel(it)" data-testid="production-bar-name">{{ many || itemLabel(it) }}</div>
        <div class="truncate text-[11px] text-content-tertiary">{{ many ? 'Change all' : kind.name }}</div>
      </div>

      <div v-if="takes.length > 1 && !many" class="custom-scrollbar flex max-w-[45%] flex-none items-center gap-1.5 overflow-x-auto p-1" data-testid="production-bar-takes">
        <button
          v-for="(take, n) in takes"
          :key="take.id"
          type="button"
          class="relative h-9 w-16 flex-none overflow-hidden rounded-media bg-matte focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          :class="take.id === chosen ? 'ring-2 ring-selection' : 'opacity-75 hover:opacity-100'"
          :aria-pressed="take.id === chosen"
          :aria-label="take.label || `Take ${n + 1}`"
          :title="take.label || `Take ${n + 1}`"
          :data-take="take.id"
          @click="editor.pickTake(it.id, take.id)"
          @pointerenter="it.kind !== 'audio' && editor.peekAt(take, $event)"
          @pointerleave="editor.peekAt(null)"
        >
          <MediaImage v-if="it.kind !== 'audio'" :media-id="take.media_id" :file-hash="take.media_hash" :thumbnail-size="128" :enable-context-menu="false" :draggable="false" container-class="w-full h-full" img-class="object-cover" />
          <span class="absolute bottom-0 right-0 bg-matte/80 px-1 font-mono text-[10px] leading-4 text-content">{{ n + 1 }}</span>
        </button>
      </div>

      <!-- Words are typed here, in reach of the picture they are on. -->
      <WordsField v-if="it.kind === 'text' && !narrow && !many" :item="it" inline class="max-w-[22rem] flex-[1_1_9rem]" />
      <Button v-if="toSay && !many" variant="primary" size="sm" class="flex-none" title="The narrator still says the old words" data-testid="production-say-caption" @click="emit('say', toSay, it.kind === 'text' ? it.text : '')">Say it too</Button>

      <SpokenField v-if="it.kind === 'audio' && !narrow && !many && isSpoken(it)" :item="it" inline class="max-w-[28rem] flex-[1_1_12rem]" @ask="emit('ask', $event)" />

      <!-- As many as there is room for; the rest are in the panel. -->
      <div class="flex h-8 min-w-0 flex-1 flex-wrap gap-1.5 overflow-hidden coarse:h-11">
        <button v-for="v in values" :key="v.group + v.label" type="button" :class="[PILL, open === v.group && from === v.label ? 'bg-overlay-strong' : 'bg-overlay-light']" :aria-expanded="open === v.group" :data-group="v.group" @click="toggle(v, $event)">
          <span class="text-content-tertiary">{{ v.label }}</span><span class="max-w-[10rem] truncate tabular-nums" :class="v.changed ? 'text-accent-hi' : ''">{{ v.value }}</span>
        </button>
      </div>

      <IconButton v-if="!narrow && !many" size="lg" title="Refer in chat" aria-label="Refer in chat" @click="emit('refer')"><ChatBubbleLeftEllipsisIcon class="h-icon-canvas w-icon-canvas" /></IconButton>
      <OverflowButton size="lg" label="More for this part" @click="openMenu" />
    </template>
    <span v-else class="flex-1" />
    <button type="button" :class="[PILL, 'bg-overlay-light']" title="Properties" data-testid="production-panel-open" @click="emit('panel')">
      <AdjustmentsHorizontalIcon class="h-icon-nav w-icon-nav" /><span :class="narrow ? 'sr-only' : ''">Properties</span>
    </button>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { AdjustmentsHorizontalIcon, ChatBubbleLeftEllipsisIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import OverflowButton from '../components/ui/OverflowButton.vue'
import { MediaImage } from '../components/media'
import { formatDb, formatSeconds, isFixedLength, isLayer, isSpoken, isWholeFrame, itemChanges, itemLabel, lineToSay, rowsOf, transitionOf } from './timeline'
import { kindOf } from './kind'
import { severalLabel } from './elements'
import { LOOKS, styleLook } from './textStyle'
import WordsField from './WordsField.vue'
import SpokenField from './SpokenField.vue'
import { useEditor } from './useProductionEditor'
import type { AudioItem, PanelGroup, VisualItem } from './types'

const props = defineProps<{
  open: PanelGroup | null
  /** Little room: the button is its glyph, and referring is in the menu. */
  narrow?: boolean
}>()
const emit = defineEmits<{
  open: [group: PanelGroup | null, at: HTMLElement]
  panel: []
  refer: []
  /** A request about the selected part for the next message. */
  ask: [text: string]
  /** The narrator is to say what a caption says now. */
  say: [line: AudioItem, words: string]
  menu: [at: { x: number; y: number; id: string }]
}>()
const PILL = 'inline-flex h-8 flex-none items-center gap-1.5 whitespace-nowrap rounded-md px-2.5 text-xs text-content transition-colors duration-150 hover:bg-overlay-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11'

const editor = useEditor()
const it = editor.selectedItem
const toSay = computed(() => lineToSay(editor.state.timeline, it.value))
const kind = computed(() => kindOf(editor.state.timeline, it.value))
const slot = computed(() => (it.value && 'slot' in it.value ? editor.state.timeline?.slots?.[it.value.slot] || null : null))
const takes = computed(() => slot.value?.takes || [])
const many = computed(() => (editor.selectedItems.value.length > 1 ? severalLabel(editor.state.timeline, editor.selectedItems.value) : ''))
const chosen = computed(() => slot.value?.chosen)

const lookName = (look?: string) => LOOKS.find(l => l.id === styleLook(look))?.name ?? 'Plain'
const KINDS: Record<string, string> = { cut: 'Cut', dissolve: 'Dissolve', wipe: 'Wipe', dip: 'Dip' }
const values = computed(() => {
  const i = it.value
  if (!i) return []
  const main = rowsOf(editor.state.timeline).main
  const at = main.findIndex(m => m.id === i.id)
  const changed = new Set(itemChanges(i).map(c => c.name))
  const out: Array<{ group: PanelGroup; label: string; value: string; changed: boolean }> = []
  if (i.kind === 'text') out.push(props.narrow && !many.value
    ? { group: 'text', label: 'Words', value: i.text.replace(/\s+/g, ' '), changed: ['text', 'look', 'size', 'fade', 'position'].some(n => changed.has(n)) }
    : { group: 'text', label: 'Look', value: lookName(i.look), changed: ['look', 'size', 'fade', 'position'].some(n => changed.has(n)) }, { group: 'text', label: 'Length', value: formatSeconds(i.duration), changed: changed.has('start') || changed.has('end') })
  const sound: typeof out = []
  if (i.kind === 'audio') sound.push({ group: 'sound', label: 'Volume', value: i.mute ? 'Muted' : formatDb(i.gain_db || 0), changed: changed.has('volume') || changed.has('fade') })
  else if (i.kind === 'clip' && i.has_audio && !i.hold) sound.push({ group: 'sound', label: 'Volume', value: i.mute ? 'Muted' : formatDb(i.volume_db || 0), changed: changed.has('volume') || changed.has('mute') })
  if (at < 0) out.push(...sound)
  if (at >= 0) {
    out.push({ group: 'timing', label: 'Length', value: formatSeconds(i.duration), changed: ['start', 'end', 'length'].some(n => changed.has(n)) })
    out.push(...sound)
    if (at > 0 || many.value) out.push({ group: 'transition', label: 'Transition', value: KINDS[transitionOf(editor.selectedItems.value.find(t => t.id !== main[0]?.id) || i).kind], changed: changed.has('transition') })
    if (i.kind === 'clip' && !isFixedLength(i)) out.push({ group: 'timing', label: 'Speed', value: `${Math.round((i.speed || 1) * 100) / 100}×`, changed: changed.has('speed') })
  }
  if (isLayer(i)) out.push({ group: 'picture', label: 'Place', value: isWholeFrame(i) ? 'Whole frame' : 'On top', changed: changed.has('position') || changed.has('opacity') })
  else if (i.kind === 'clip' || i.kind === 'still') {
    const f = (i as VisualItem).frame || {}
    const zoom = Number(f.zoom) || 1
    out.push({ group: 'picture', label: 'Framing', value: `${f.mode === 'fit' ? 'Fit' : 'Fill'}${zoom > 1 ? ` ${Math.round(zoom * 100) / 100}×` : ''}`, changed: changed.has('framing') || changed.has('move') })
  }
  if (i.kind === 'clip' || i.kind === 'still') out.push({ group: 'color', label: 'Color', value: i.adjust ? 'Adjusted' : 'As is', changed: changed.has('color') })
  return out
})

/** The value that was clicked: two can open the same group. */
const from = ref('')
function toggle(v: { group: PanelGroup; label: string }, e: MouseEvent) {
  const close = props.open === v.group && from.value === v.label
  from.value = v.label
  emit('open', close ? null : v.group, e.currentTarget as HTMLElement)
}

function openMenu(e: MouseEvent) {
  const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
  if (it.value) emit('menu', { x: r.left, y: r.bottom + 4, id: it.value.id })
}
</script>
