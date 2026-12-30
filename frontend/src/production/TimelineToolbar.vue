<template>
  <div class="flex min-w-0 items-center justify-between gap-2" data-testid="production-toolbar">
    <div class="flex flex-none items-center">
      <IconButton title="Undo" aria-label="Undo" :disabled="!editor.canUndo.value" data-testid="production-undo" @click="editor.undo()">
        <ArrowUturnLeftIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Redo" aria-label="Redo" :disabled="!editor.canRedo.value" data-testid="production-redo" @click="editor.redo()">
        <ArrowUturnRightIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <span class="mx-1.5 h-4 w-px bg-edge-subtle" />
      <Button variant="ghost" size="sm" class="gap-1.5" :title="editor.splitAt.value == null ? 'Move the playhead into a shot or a sound to split it' : 'Cut what is selected in two at the playhead (S)'" :disabled="editor.splitAt.value == null" data-testid="production-split" @click="editor.split()">
        <ScissorsIcon class="h-icon-inline w-icon-inline" /><span :class="narrow ? 'sr-only' : ''">Split</span>
      </Button>
      <template v-if="!narrow && editor.selectedItems.value.length < 2">
        <component :is="wide ? Button : IconButton" v-for="t in tools" :key="t.id" :variant="wide ? 'ghost' : undefined" :size="wide ? 'sm' : undefined" class="gap-1.5" :title="t.title" :aria-label="t.label" :disabled="t.disabled" :data-tool="t.id" @click="t.run($event)">
          <component :is="t.icon" class="h-icon-inline w-icon-inline" /><span v-if="wide">{{ t.label }}</span>
        </component>
        <span class="mx-1.5 h-4 w-px bg-edge-subtle" />
      </template>
      <Button variant="ghost" size="sm" class="gap-1.5" title="Add clips, words or sound" data-testid="production-add" @click.stop="emit('add', $event.currentTarget as HTMLElement)">
        <PlusIcon class="h-icon-inline w-icon-inline" /><span :class="narrow ? 'sr-only' : ''">Add</span>
      </Button>
    </div>
    <!-- Zoom: the scale stays put while editing; Fit shows the whole video again. -->
    <div class="flex flex-none items-center">
      <Button
        variant="ghost"
        size="sm"
        class="gap-1.5"
        :class="editor.session.keyframes ? 'bg-selection/15 text-content' : ''"
        title="Show the keyframes of the selected words and graphics"
        :aria-pressed="editor.session.keyframes"
        data-testid="production-keyframes"
        @click="toggleKeyframes"
      >
        <svg viewBox="0 0 16 16" class="h-icon-inline w-icon-inline" aria-hidden="true"><path d="M8 2.5 13.5 8 8 13.5 2.5 8Z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" /></svg><span :class="wide ? '' : 'sr-only'">Keyframes</span>
      </Button>
      <IconButton title="Zoom out (-, or Alt and scroll)" aria-label="Zoom out" :disabled="!canZoomOut" @click="emit('zoom', 1 / 1.6)">
        <MagnifyingGlassMinusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Zoom in (=, or Alt and scroll)" aria-label="Zoom in" :disabled="!canZoomIn" @click="emit('zoom', 1.6)">
        <MagnifyingGlassPlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <Button variant="ghost" size="sm" title="Show the whole video" data-testid="production-fit" @click="emit('fit')">Fit</Button>
    </div>
  </div>
</template>

<script setup lang="ts">
// The tools under the strip, away from the play controls: undo and redo of hand edits, split, add, and zoom.
import { computed } from 'vue'
import { ArrowPathRoundedSquareIcon, ArrowUturnLeftIcon, ArrowUturnRightIcon, Square2StackIcon, MagnifyingGlassMinusIcon, MagnifyingGlassPlusIcon, PlusIcon, ScissorsIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import { TrimEndIcon, TrimStartIcon } from './trimIcons'
import { canDuplicate } from './adding'
import { swapLabel } from './timeline'
import { useEditor } from './useProductionEditor'

defineProps<{ canZoomIn: boolean; canZoomOut: boolean; narrow?: boolean; /** Room for names beside the glyphs. */ wide?: boolean }>()
const emit = defineEmits<{ add: [at: HTMLElement]; zoom: [ratio: number]; fit: []; swap: [at: HTMLElement] }>()
const editor = useEditor()
function toggleKeyframes() {
  editor.session.keyframes = !editor.session.keyframes
  if (!editor.session.keyframes) editor.state.keys = []
}
/** What is done most to the kind of part that is selected; the rest is in its menu. */
const tools = computed(() => {
  const it = editor.selectedItem.value
  if (!it) return []
  const off = !editor.trimmable.value
  const where = off ? 'Move the playhead into it to trim it there' : null
  return [
    { id: 'trim-start', label: 'Trim start', icon: TrimStartIcon, title: where || 'Cut off what is before the playhead (Q)', disabled: off, run: () => editor.trimToPlayhead('start') },
    { id: 'trim-end', label: 'Trim end', icon: TrimEndIcon, title: where || 'Cut off what is after the playhead (W)', disabled: off, run: () => editor.trimToPlayhead('end') },
    ...(!canDuplicate(it) ? [] : [{ id: 'duplicate', label: 'Duplicate', icon: Square2StackIcon, title: 'Duplicate (Ctrl D)', disabled: false, run: () => editor.duplicate(it.id) }]),
    ...('slot' in it ? [{ id: 'swap', label: 'Swap', icon: ArrowPathRoundedSquareIcon, title: swapLabel(it), disabled: false, run: (e: MouseEvent) => emit('swap', e.currentTarget as HTMLElement) }] : []),
  ]
})
</script>
