<template>
  <div class="space-y-2" data-testid="slideshow-production-controls">
    <div v-if="editor.dirty.value || state.saving || editor.canUndo.value || editor.canRedo.value" class="flex items-center gap-1">
      <Button v-if="editor.dirty.value || state.saving" variant="primary" size="sm" :loading="state.saving" :disabled="state.saving" data-testid="slideshow-production-save" @click="$emit('save')">Save version</Button>
      <Button v-if="editor.dirty.value" variant="ghost" size="sm" :disabled="state.saving" @click="editor.reset()">Reset</Button>
      <Spinner v-if="state.updating && !state.saving" size="sm" class="text-content-muted" />
      <div class="flex-1"></div>
      <IconButton title="Undo" aria-label="Undo" :disabled="!editor.canUndo.value || state.saving" @click="editor.undo()"><ArrowUturnLeftIcon class="h-3.5 w-3.5" /></IconButton>
      <IconButton title="Redo" aria-label="Redo" :disabled="!editor.canRedo.value || state.saving" @click="editor.redo()"><ArrowUturnRightIcon class="h-3.5 w-3.5" /></IconButton>
    </div>
    <div v-if="state.error || state.failure" class="break-words text-xs text-red-400" role="alert">{{ state.error ? `Couldn't update the video: ${state.error.error}` : state.failure }}</div>
    <div :inert="state.saving || undefined"><ControlsPanel /></div>
  </div>
</template>

<script setup lang="ts">
// The video's own controls beside the slideshow. Keyed by the editor, which it hands down.
import { ArrowUturnLeftIcon, ArrowUturnRightIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import Spinner from '../components/ui/Spinner.vue'
import ControlsPanel from './ControlsPanel.vue'
import { provideEditor, type ProductionEditor } from './useProductionEditor'

const props = defineProps<{ editor: ProductionEditor }>()
defineEmits<{ save: [] }>()
provideEditor(props.editor)
const state = props.editor.state
</script>
