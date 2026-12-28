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
      <Button variant="ghost" size="sm" class="gap-1.5" title="Cut what is selected in two at the playhead (S)" :disabled="editor.splitAt.value == null" data-testid="production-split" @click="editor.split()">
        <ScissorsIcon class="h-icon-inline w-icon-inline" /><span :class="narrow ? 'sr-only' : ''">Split</span>
      </Button>
      <Button variant="ghost" size="sm" class="gap-1.5" title="Add clips, words or sound" data-testid="production-add" @click.stop="emit('add', $event.currentTarget as HTMLElement)">
        <PlusIcon class="h-icon-inline w-icon-inline" /><span :class="narrow ? 'sr-only' : ''">Add</span>
      </Button>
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
// The tools under the strip, away from the play controls: undo and redo of hand edits, split, add, and zoom.
import { ArrowUturnLeftIcon, ArrowUturnRightIcon, MagnifyingGlassMinusIcon, MagnifyingGlassPlusIcon, PlusIcon, ScissorsIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import { useEditor } from './useProductionEditor'

defineProps<{ canZoomIn: boolean; canZoomOut: boolean; narrow?: boolean }>()
const emit = defineEmits<{ add: [at: HTMLElement]; zoom: [ratio: number]; fit: [] }>()
const editor = useEditor()
</script>
