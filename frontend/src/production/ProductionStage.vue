<template>
  <div ref="rootRef" class="flex min-h-0 min-w-0 flex-1 overflow-hidden" :class="place.beside ? 'flex-row' : 'flex-col'" data-testid="production-stage" :data-placement="place.beside ? 'beside' : 'below'">
    <div class="flex min-h-0 min-w-0 flex-col" :class="place.beside ? 'flex-1' : 'flex-none'">
      <ProductionViewer :class="place.beside ? 'flex-1' : 'flex-none'" :style="place.beside ? null : { height: place.viewer + 'px' }" />
      <ProductionTransport class="flex-none pt-1" />
      <ProductionTimeline class="flex-none pt-1" />
    </div>
    <div
      class="custom-scrollbar min-h-0 min-w-0 overflow-y-auto overflow-x-hidden bg-surface px-3 py-3"
      :class="place.beside ? 'w-72 flex-none border-l border-edge-subtle' : 'flex-1 border-t border-edge-subtle'"
      data-testid="production-panel"
    >
      <div class="space-y-4">
        <!-- What needs attention first: a failed run, changes that no longer fit, unsaved changes. -->
        <div v-if="state.error" class="space-y-0.5 text-xs" role="alert" data-testid="production-error" :title="state.error.line ? `Line ${state.error.line}` : undefined">
          <div class="font-medium text-red-400">Couldn't update the video</div>
          <div class="break-words font-mono text-[11px] text-content-secondary">{{ state.error.error }}</div>
        </div>
        <div v-else-if="state.failure" class="text-xs text-red-400" role="alert">{{ state.failure }}</div>

        <div v-if="orphans.length" class="flex items-center justify-between gap-2 text-xs text-content-secondary" data-testid="production-orphans">
          <span class="min-w-0">{{ orphans.length === 1 ? 'One change' : `${orphans.length} changes` }} no longer {{ orphans.length === 1 ? 'matches' : 'match' }} anything.</span>
          <Button variant="ghost" size="sm" class="flex-none" @click="discardStray">Discard</Button>
        </div>

        <div v-if="editor.dirty.value || state.saving" class="flex flex-wrap items-center gap-2" data-testid="production-save-row">
          <Button variant="primary" size="sm" :loading="state.saving" :disabled="state.saving || !editor.dirty.value" data-testid="production-save" @click="save">Save version</Button>
          <Button variant="ghost" size="sm" :disabled="state.saving || !editor.dirty.value" @click="editor.reset()">Reset</Button>
          <Spinner v-if="state.updating && !state.saving" size="sm" class="text-content-muted" />
        </div>

        <SelectionPanel :title="title" @refer="emit('refer', $event)" />
        <ControlsPanel />

        <details class="text-xs" @toggle="onCodeToggle">
          <summary class="cursor-pointer select-none text-content-tertiary hover:text-content">Code</summary>
          <div v-if="code.loading" class="mt-2"><Spinner size="sm" /></div>
          <div v-else-if="code.failed" class="mt-2 text-content-muted">Couldn't load the code.</div>
          <pre v-else-if="code.source" class="custom-scrollbar mt-2 max-h-72 overflow-auto rounded-md bg-field p-2 font-mono text-[11px] leading-relaxed text-content-secondary">{{ code.source }}</pre>
        </details>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
// A video built from clips, opened as a live timeline: the picture, the transport and the
// strip, with the selection and the knobs beside the picture when there is room for both,
// under the strip when there is not.
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import Button from '../components/ui/Button.vue'
import Spinner from '../components/ui/Spinner.vue'
import { addToast } from '../composables/useToasts'
import ProductionViewer from './ProductionViewer.vue'
import ProductionTransport from './ProductionTransport.vue'
import ProductionTimeline from './ProductionTimeline.vue'
import SelectionPanel from './SelectionPanel.vue'
import ControlsPanel from './ControlsPanel.vue'
import { createProductionEditor, provideEditor } from './useProductionEditor'
import { discardOrphans } from './edits'
import { fetchProgram, type SavedVersion } from './api'
import type { referenceFor } from './timeline'

const props = defineProps<{
  mediaId: number
  assetId: number | null
  chatId?: number | string | null
  title?: string | null
}>()
const emit = defineEmits<{
  saved: [result: SavedVersion]
  refer: [reference: ReturnType<typeof referenceFor>]
}>()

const editor = createProductionEditor({
  mediaId: () => props.mediaId,
  assetId: () => props.assetId,
  chatId: () => props.chatId ?? null,
})
provideEditor(editor)
const state = editor.state
onMounted(() => { void editor.load() })
onBeforeUnmount(() => editor.dispose())

// ---- layout ----------------------------------------------------------------------------

const PANEL = 288
const rootRef = ref<HTMLElement | null>(null)
const box = reactive({ width: 0, height: 0 })
let observer: ResizeObserver | null = null
onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !rootRef.value) return
  observer = new ResizeObserver(([entry]) => {
    box.width = entry.contentRect.width
    box.height = entry.contentRect.height
  })
  observer.observe(rootRef.value)
})
onBeforeUnmount(() => observer?.disconnect())

// The panel goes where the picture loses least: beside a picture that leaves
// the width free, under the strip when the stage is narrow or tall.
const place = computed(() => {
  const { width, height } = box
  const doc = state.timeline
  const aspect = doc && doc.width > 0 && doc.height > 0 ? doc.width / doc.height : 16 / 9
  const chrome = 200 // transport and strip
  if (!width || !height) return { beside: false, viewer: 180 }
  const fitted = (w: number, h: number) => Math.max(0, Math.min(w, h * aspect))
  const deck = Math.max(180, height * 0.3)
  const beside = width - PANEL >= 360 && fitted(width - PANEL, height - chrome) * 1.1 >= fitted(width, height - chrome - deck)
  const viewer = Math.round(Math.max(120, Math.min(width / aspect, height - chrome - 160, height * 0.55)))
  return { beside, viewer }
})

// ---- actions ---------------------------------------------------------------------------

const orphans = computed(() => state.timeline?.orphans || [])
function discardStray() {
  const list = orphans.value
  editor.edit(e => discardOrphans(e, list))
}

async function save() {
  try {
    const saved = await editor.saveVersion('Edited by hand')
    if (!saved) return
    addToast(`Saved version ${saved.revision_number}`, 'success')
    emit('saved', saved)
  } catch (error: any) {
    addToast(error?.response?.data?.detail || "Couldn't save the version", 'error')
  }
}

const code = reactive({ loading: false, failed: false, source: '' })
async function onCodeToggle(event: Event) {
  if (!(event.target as HTMLDetailsElement).open || code.source || code.loading) return
  code.loading = true
  code.failed = false
  try {
    code.source = (await fetchProgram(props.mediaId)).source || ''
  } catch {
    code.failed = true
  } finally {
    code.loading = false
  }
}

defineExpose({ togglePlayback: () => editor.togglePlayback() })
</script>
