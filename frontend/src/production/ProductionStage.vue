<template>
  <!-- Out to the split view's edges: the editor has bars of its own. -->
  <div
    ref="rootRef"
    class="-mx-3 -mt-3 flex min-h-0 min-w-0 flex-1 overflow-hidden"
    :class="place.beside ? 'flex-row' : 'flex-col'"
    data-testid="production-stage"
    :data-placement="place.beside ? 'beside' : 'below'"
    @pointerenter="pointerInside = true"
    @pointerleave="pointerInside = false"
  >
    <div class="flex min-h-0 min-w-0 flex-col" :class="place.beside ? 'flex-1' : 'flex-none'">
      <ProductionViewer :class="place.beside ? 'flex-1' : 'flex-none'" :style="place.beside ? null : { height: place.viewer + 'px' }" />
      <div ref="chromeRef" class="flex-none bg-surface">
        <ProductionTransport :class="tall ? 'py-1.5' : 'py-0.5'" />
        <div class="border-t border-edge-subtle px-2 pb-1" :class="tall ? 'space-y-1.5 pt-1.5' : 'space-y-0.5 pt-0.5'">
          <TimelineToolbar
            :can-zoom-in="stripRef?.canZoomIn ?? false"
            :can-zoom-out="stripRef?.canZoomOut ?? false"
            @zoom="stripRef?.zoomBy($event)"
            @fit="stripRef?.fitAll()"
          />
          <ProductionTimeline ref="stripRef" :tall="tall" @menu="menu = $event" />
        </div>
      </div>
    </div>
    <div
      ref="panelRef"
      class="custom-scrollbar flex min-h-0 min-w-0 flex-col overflow-y-auto overflow-x-hidden bg-surface"
      :class="place.beside ? 'w-80 flex-none border-l border-edge-subtle' : 'flex-1 border-t border-edge-subtle'"
      data-testid="production-panel"
    >
      <!-- Always in reach: keeping or dropping what was changed. -->
      <div v-if="editor.dirty.value || state.saving" class="sticky top-0 z-10 flex flex-none items-center gap-2 border-b border-edge-subtle bg-surface px-4 py-2" data-testid="production-save-row">
        <span class="min-w-0 flex-1 truncate text-xs text-content-secondary">Unsaved changes</span>
        <Spinner v-if="state.updating && !state.saving" size="sm" class="text-content-muted" />
        <Button variant="ghost" size="sm" :disabled="state.saving || !editor.dirty.value" @click="editor.reset()">Discard</Button>
        <Button variant="primary" size="sm" :loading="state.saving" :disabled="state.saving || !editor.dirty.value" data-testid="production-save" @click="save">Save version</Button>
      </div>

      <div class="space-y-4 px-4 py-4">
        <!-- What needs attention first: a failed run, changes that no longer fit. -->
        <div v-if="state.error" class="space-y-0.5 text-xs" role="alert" data-testid="production-error" :title="state.error.line ? `Line ${state.error.line}` : undefined">
          <div class="font-medium text-red-400">Couldn't update the video</div>
          <div class="break-words font-mono text-[11px] text-content-secondary">{{ state.error.error }}</div>
        </div>
        <div v-else-if="state.failure" class="text-xs text-red-400" role="alert">{{ state.failure }}</div>

        <div v-if="orphans.length" class="flex items-center justify-between gap-2 text-xs text-content-secondary" data-testid="production-orphans">
          <span class="min-w-0">{{ orphans.length === 1 ? 'One change' : `${orphans.length} changes` }} no longer {{ orphans.length === 1 ? 'matches' : 'match' }} anything.</span>
          <Button variant="ghost" size="sm" class="flex-none" @click="discardStray">Discard</Button>
        </div>

        <SelectionPanel :title="title" @refer="emit('refer', $event)" @menu="menu = $event" />
      </div>

      <!-- What belongs to no one shot. -->
      <section class="space-y-3 border-t border-edge-subtle px-4 py-4" data-testid="production-whole">
        <div class="text-sm font-semibold text-content">Whole video</div>
        <div class="columns-[15rem] gap-x-10 [&>*]:mb-4 [&>*]:break-inside-avoid">
        <ControlsPanel />

        <section v-if="removed.length" class="space-y-1" data-testid="production-removed">
          <div class="text-xs font-semibold text-content">Removed shots</div>
          <div class="divide-y divide-edge-subtle">
            <div v-for="r in removed" :key="r.id" class="flex items-center gap-2 py-1.5" :data-removed="r.id">
              <div v-if="r.media_id" class="h-6 w-10 flex-none overflow-hidden rounded-media bg-matte">
                <MediaImage :media-id="r.media_id" :thumbnail-size="128" :enable-context-menu="false" :draggable="false" container-class="w-full h-full" img-class="object-cover" />
              </div>
              <span class="min-w-0 flex-1 truncate text-xs text-content-secondary">{{ r.label || 'Shot' }}</span>
              <Button variant="ghost" size="sm" class="flex-none" @click="editor.restore(r.id)">Put back</Button>
            </div>
          </div>
        </section>

        <section v-if="warnings.length" class="space-y-1" data-testid="production-warnings">
          <div class="text-xs font-semibold text-content">Notes</div>
          <ul class="space-y-1 text-xs text-content-tertiary">
            <li v-for="(w, i) in warnings" :key="i">{{ w }}</li>
          </ul>
        </section>

        <details class="text-xs" @toggle="onCodeToggle">
          <summary class="cursor-pointer select-none text-content-tertiary hover:text-content">Code</summary>
          <div v-if="code.loading" class="mt-2"><Spinner size="sm" /></div>
          <div v-else-if="code.failed" class="mt-2 text-content-muted">Couldn't load the code.</div>
          <pre v-else-if="code.source" class="custom-scrollbar mt-2 max-h-72 overflow-auto rounded-md bg-field p-2 font-mono text-[11px] leading-relaxed text-content-secondary">{{ code.source }}</pre>
        </details>
        </div>
      </section>
    </div>
    <ActionMenu v-if="menu" :x="menu.x" :y="menu.y" :actions="menuActions" @close="menu = null" />
  </div>
</template>

<script setup lang="ts">
// A video built from clips, opened as a live timeline: the picture, the transport and the
// strip, with the selection and the knobs beside the picture when there is room for both,
// under the strip when there is not.
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import ActionMenu from '../components/ActionMenu.vue'
import Button from '../components/ui/Button.vue'
import Spinner from '../components/ui/Spinner.vue'
import { MediaImage } from '../components/media'
import { addToast } from '../composables/useToasts'
import { hasEscapeLayer } from '../utils/escapeLayers'
import ProductionViewer from './ProductionViewer.vue'
import ProductionTransport from './ProductionTransport.vue'
import TimelineToolbar from './TimelineToolbar.vue'
import ProductionTimeline from './ProductionTimeline.vue'
import SelectionPanel from './SelectionPanel.vue'
import ControlsPanel from './ControlsPanel.vue'
import { createProductionEditor, provideEditor } from './useProductionEditor'
import { discardOrphans } from './edits'
import { fetchProgram, type SavedVersion } from './api'
import { allItems, readableWarnings, referenceFor, rowsOf } from './timeline'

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

const PANEL = 320
const rootRef = ref<HTMLElement | null>(null)
const chromeRef = ref<HTMLElement | null>(null)
const stripRef = ref<InstanceType<typeof ProductionTimeline> | null>(null)
const box = reactive({ width: 0, height: 0, chrome: 230 })
const tall = computed(() => box.height >= 780)
let observer: ResizeObserver | null = null
onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !rootRef.value) return
  observer = new ResizeObserver(() => {
    box.width = rootRef.value?.clientWidth || 0
    box.height = rootRef.value?.clientHeight || 0
    // The bars and the strip: as tall as the tracks the video has.
    box.chrome = chromeRef.value?.offsetHeight || box.chrome
  })
  observer.observe(rootRef.value)
  if (chromeRef.value) observer.observe(chromeRef.value)
})
onBeforeUnmount(() => observer?.disconnect())

// The panel goes where the picture loses least: beside a picture that leaves
// the width free, under the strip when the stage is narrow. Below, the picture
// comes first and the panel scrolls in what is left; a tall or square video
// prefers the panel beside it.
const place = computed(() => {
  const { width, height, chrome } = box
  const doc = state.timeline
  const aspect = doc && doc.width > 0 && doc.height > 0 ? doc.width / doc.height : 16 / 9
  if (!width || !height) return { beside: false, viewer: 180 }
  const fitted = (w: number, h: number) => Math.max(0, Math.min(w, h * aspect))
  // Below, the panel keeps enough height to show the first rows of every group.
  const panel = Math.min(260, Math.max(112, height * 0.26))
  const viewer = Math.round(Math.max(120, Math.min(width / aspect, height - chrome - panel)))
  const room = width - PANEL >= 280 && height - chrome >= 160
  const beside = room && (aspect <= 1.15 || fitted(width - PANEL, height - chrome) * 1.1 >= fitted(width, viewer))
  return { beside, viewer }
})

// ---- a part's menu: the way to do by tap what a drag or a key does ----------------------

const menu = ref<{ x: number; y: number; id: string } | null>(null)
const menuActions = computed(() => {
  const id = menu.value?.id
  const it = allItems(state.timeline).find(i => i.id === id)
  if (!id || !it) return []
  const main = rowsOf(state.timeline).main
  const at = main.findIndex(m => m.id === id)
  const refer = { id: 'refer', label: 'Refer in chat', action: () => emit('refer', referenceFor(it, props.title)) }
  if (at < 0) return [refer]
  return [
    refer,
    { id: 'divider' },
    { id: 'left', label: 'Move left', disabled: at === 0, action: () => editor.moveItem(id, at - 1) },
    { id: 'right', label: 'Move right', disabled: at === main.length - 1, action: () => editor.moveItem(id, at + 1) },
    { id: 'divider' },
    { id: 'remove', label: 'Remove from the video', shortcut: 'Del', danger: true, action: () => editor.remove(id) },
  ]
})

// Another part starts at the top of its panel, where its name is; a transition scrolls to its own group.
const panelRef = ref<HTMLElement | null>(null)
watch(() => state.selected, () => {
  if (state.focus !== 'transition') panelRef.value?.scrollTo({ top: 0 })
})

// ---- actions ---------------------------------------------------------------------------

const orphans = computed(() => state.timeline?.orphans || [])
const removed = computed(() => state.timeline?.removed || [])
const warnings = computed(() => readableWarnings(state.timeline))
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

// ---- keys ------------------------------------------------------------------------------
// The editor's keys work while the pointer or the focus is in it, and never
// while a field has the focus (the chat's composer shares the page). Handled
// keys are taken before the split view sees them, so Space and the arrows
// act once, here.

const pointerInside = ref(false)
const FIELD = 'input:not([type="range"]),textarea,select,[contenteditable]:not([contenteditable="false"])'
let spaceTaken = false

function ours(e: KeyboardEvent): boolean {
  const root = rootRef.value
  if (!root || e.defaultPrevented || e.altKey || hasEscapeLayer()) return false
  const target = e.target as HTMLElement | null
  if (target?.closest?.(FIELD)) return false
  const active = document.activeElement as HTMLElement | null
  if (active && root.contains(active)) return true
  // The pointer is over the editor and the focus is nowhere in particular, or around it.
  return pointerInside.value && (!active || active === document.body || active.contains(root))
}

function onKeydown(e: KeyboardEvent) {
  if (!ours(e)) return
  const mod = e.ctrlKey || e.metaKey
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key
  const take = () => { e.preventDefault(); e.stopPropagation() }
  const doc = state.timeline
  if (mod) {
    if (key === 'z') { take(); if (e.shiftKey) editor.redo(); else editor.undo() }
    else if (key === 'y' && e.ctrlKey) { take(); editor.redo() }
    return
  }
  if (!doc) return
  const target = e.target as HTMLElement | null
  // A control in the panel keeps Space and Enter for itself.
  const panelControl = !!target?.closest?.('[data-testid="production-panel"] button, [data-testid="production-panel"] [role="button"], summary')
  // A focused slider keeps the arrows, Home and End; the rest of the keys are the editor's.
  if (target?.matches?.('input[type="range"]') && /^(Arrow|Home$|End$|Page)/.test(key)) return
  switch (key) {
    case ' ':
      if (panelControl) return
      take(); spaceTaken = true; editor.togglePlayback(); break
    case 'ArrowLeft': take(); if (e.shiftKey) editor.stepSeconds(-1); else editor.stepFrames(-1); break
    case 'ArrowRight': take(); if (e.shiftKey) editor.stepSeconds(1); else editor.stepFrames(1); break
    case 'ArrowUp': take(); editor.jumpCut(-1); break
    case 'ArrowDown': take(); editor.jumpCut(1); break
    case 'Home': take(); editor.pause(); editor.seek(0); break
    case 'End': take(); editor.pause(); editor.seek(doc.duration); break
    case 'j': take(); editor.shuttleBack(); break
    case 'k': take(); editor.pause(); break
    case 'l': take(); editor.play(); break
    case 'Delete':
    case 'Backspace': {
      const id = state.selected
      if (!id || !rowsOf(doc).main.some(m => m.id === id)) return
      take(); editor.remove(id); break
    }
  }
}

// A focused button would also click on Space's release.
function onKeyup(e: KeyboardEvent) {
  if (e.key === ' ' && spaceTaken) {
    spaceTaken = false
    e.preventDefault()
    e.stopPropagation()
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown, true)
  window.addEventListener('keyup', onKeyup, true)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown, true)
  window.removeEventListener('keyup', onKeyup, true)
})

defineExpose({ togglePlayback: () => editor.togglePlayback() })
</script>
