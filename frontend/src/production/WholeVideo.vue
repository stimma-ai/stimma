<template>
  <!-- What belongs to no one shot: the video's own controls, what was taken out, notes, the code. -->
  <section class="space-y-3" data-testid="production-whole">
    <div class="text-sm font-semibold text-content">Whole video</div>
    <div class="columns-[15rem] gap-x-10 [&>*]:mb-4 [&>*]:break-inside-avoid">
      <ShapeControl />

      <ControlsPanel />

      <InspectorRow label="Fade out at end" :value="endFade" :min="0" :max="3" :step="0.1" :format="formatSeconds" :changed="editor.state.draft.params['@end_fade'] !== undefined" data-testid="production-end-fade" @update="editor.setEndFade($event)" @reset="editor.edit(e => setParam(e, END_FADE, undefined))" />

      <Button v-if="heardShots(editor.state.timeline).length > 1" variant="secondary" size="sm" class="w-full" title="Bring every shot's own sound to about the same loudness" :loading="evening" :disabled="evening" data-testid="production-even-sound" @click="even">Even out the shots' sound</Button>

      <section v-if="removed.length" class="space-y-1" data-testid="production-removed">
        <div class="text-xs font-semibold text-content">Removed</div>
        <div class="divide-y divide-edge-subtle">
          <div v-for="r in removed" :key="r.id" class="flex items-center gap-2 py-1.5" :data-removed="r.id">
            <div v-if="r.media_id" class="h-6 w-10 flex-none overflow-hidden rounded-media bg-matte">
              <MediaImage :media-id="r.media_id" :thumbnail-size="128" :enable-context-menu="false" :draggable="false" container-class="w-full h-full" img-class="object-cover" />
            </div>
            <span class="min-w-0 flex-1 truncate text-xs text-content-secondary">{{ r.label || 'Shot' }}</span>
            <Button variant="ghost" size="sm" class="flex-none" @click="r.group ? editor.restoreTemplate(r.group) : editor.restore(r.id)">Put back</Button>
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
</template>

<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { addToast, reportActionError } from '../composables/useToasts'
import { heardShots } from './adding'
import Button from '../components/ui/Button.vue'
import Spinner from '../components/ui/Spinner.vue'
import { MediaImage } from '../components/media'
import ControlsPanel from './ControlsPanel.vue'
import ShapeControl from './ShapeControl.vue'
import { fetchProgram } from './api'
import InspectorRow from './InspectorRow.vue'
import { END_FADE, setParam } from './edits'
import { allItems, formatSeconds, readableWarnings } from './timeline'
import { TEMPLATE_NAMES } from './elements'
import type { RemovedItem } from './types'
import { useEditor } from './useProductionEditor'

const evening = ref(false)
async function even() {
  evening.value = true
  try {
    const n = await editor.evenSound()
    addToast(n ? `Changed the volume of ${n} ${n === 1 ? 'shot' : 'shots'}` : 'The shots are about as loud as each other already', n ? 'success' : 'info')
  } catch (error) { reportActionError("Couldn't measure the sound.", error) } finally { evening.value = false }
}

const props = defineProps<{ mediaId: number }>()
const editor = useEditor()
// A template removed whole is one row, put back whole.
const removed = computed(() => {
  const doc = editor.state.timeline
  const shown = new Set(allItems(doc).map(i => i.template?.id).filter(Boolean))
  const rows: Array<RemovedItem & { group?: string }> = []
  for (const r of doc?.removed || []) {
    const t = r.template
    if (!t || shown.has(t.id)) rows.push(r)
    else if (!rows.some(x => x.group === t.id)) rows.push({ ...r, id: t.id, label: TEMPLATE_NAMES[t.name] || 'Template', group: t.id })
  }
  return rows
})
const endFade = computed(() => Math.round((Number(editor.paramNow(END_FADE)) || 0) * 100) / 100)
const warnings = computed(() => readableWarnings(editor.state.timeline))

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
</script>
