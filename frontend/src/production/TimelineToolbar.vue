<template>
  <div class="flex min-w-0 items-center justify-between gap-2" data-testid="production-toolbar">
    <div class="flex flex-none items-center">
      <IconButton title="Undo" aria-label="Undo" :disabled="!editor.canUndo.value" data-testid="production-undo" @click="editor.undo()">
        <ArrowUturnLeftIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Redo" aria-label="Redo" :disabled="!editor.canRedo.value" data-testid="production-redo" @click="editor.redo()">
        <ArrowUturnRightIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton :title="removable ? `Remove ${removable.label} (Delete)` : 'Remove'" aria-label="Remove from the video" :disabled="!removable" data-testid="production-remove" @click="removable && editor.remove(removable.id)">
        <TrashIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
    <!-- Zoom: the scale stays put while editing; Fit shows the whole video again. -->
    <div class="flex flex-none items-center">
      <IconButton title="Zoom out" aria-label="Zoom out" :disabled="!canZoomOut" @click="emit('zoom', 1 / 1.6)">
        <MagnifyingGlassMinusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <IconButton title="Zoom in" aria-label="Zoom in" :disabled="!canZoomIn" @click="emit('zoom', 1.6)">
        <MagnifyingGlassPlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <Button variant="ghost" size="sm" title="Show the whole video" data-testid="production-fit" @click="emit('fit')">Fit</Button>
    </div>
  </div>
</template>

<script setup lang="ts">
// The tools over the strip: undo and redo of hand edits, removing the selected shot, zoom.
import { computed } from 'vue'
import { ArrowUturnLeftIcon, ArrowUturnRightIcon, MagnifyingGlassMinusIcon, MagnifyingGlassPlusIcon, TrashIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import { itemLabel, rowsOf } from './timeline'
import { useEditor } from './useProductionEditor'

defineProps<{ canZoomIn: boolean; canZoomOut: boolean }>()
const emit = defineEmits<{ zoom: [ratio: number]; fit: [] }>()
const editor = useEditor()
/** The selected shot or card; only the main track's items can be taken out by hand. */
const removable = computed(() => {
  const it = rowsOf(editor.state.timeline).main.find(m => m.id === editor.state.selected)
  return it ? { id: it.id, label: itemLabel(it) } : null
})
</script>
