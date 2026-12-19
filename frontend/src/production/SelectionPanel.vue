<template>
  <section class="space-y-3" data-testid="production-selection">
    <div v-if="!it" class="text-xs text-content-muted">Select a shot on the timeline to change it.</div>
    <template v-else>
      <div class="flex items-start gap-2">
        <div class="min-w-0 flex-1">
          <div class="truncate text-sm font-medium text-content" :title="itemLabel(it)">{{ itemLabel(it) }}</div>
          <div class="font-mono text-xs tabular-nums text-content-muted">{{ formatClock(it.start) }}–{{ formatClock(it.start + it.duration) }}</div>
        </div>
        <Button variant="secondary" size="sm" class="flex-none gap-1.5" data-testid="production-refer" @click="refer">
          <CheckIcon v-if="referred" class="h-icon-inline w-icon-inline" />
          <ChatBubbleLeftEllipsisIcon v-else class="h-icon-inline w-icon-inline" />
          {{ referred ? 'Added' : 'Refer in chat' }}
        </Button>
      </div>

      <!-- Each change made by hand, each with its own undo. -->
      <div v-if="changes.length || draftTake" class="flex flex-wrap gap-1.5" data-testid="production-changes">
        <span v-for="c in changes" :key="c.name" class="inline-flex h-6 items-center gap-1 rounded-md bg-overlay-subtle pl-2 pr-0.5 text-xs text-content coarse:h-11">
          {{ c.label }}
          <button type="button" class="flex h-5 w-5 items-center justify-center rounded text-content-tertiary hover:bg-overlay-medium hover:text-content coarse:h-11 coarse:w-11" :title="`Undo ${c.label.toLowerCase()}`" :aria-label="`Undo ${c.label.toLowerCase()}`" @click="undo(c.keys)">
            <ArrowUturnLeftIcon class="h-3 w-3" />
          </button>
        </span>
        <span v-if="draftTake" class="inline-flex h-6 items-center gap-1 rounded-md bg-overlay-subtle pl-2 pr-0.5 text-xs text-content coarse:h-11">
          Take
          <button type="button" class="flex h-5 w-5 items-center justify-center rounded text-content-tertiary hover:bg-overlay-medium hover:text-content coarse:h-11 coarse:w-11" title="Undo take" aria-label="Undo take" @click="undoTake">
            <ArrowUturnLeftIcon class="h-3 w-3" />
          </button>
        </span>
      </div>

      <!-- Takes: pick one. -->
      <div v-if="slot && slot.takes.length > 1" class="space-y-1.5">
        <div class="text-xs font-semibold text-content-secondary">Takes</div>
        <div class="grid grid-cols-2 gap-2" data-testid="production-takes">
          <button
            v-for="take in slot.takes"
            :key="take.id"
            type="button"
            class="min-w-0 rounded-md p-1 text-left transition-colors duration-150 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="take.id === slot.chosen ? 'bg-selection/15' : ''"
            :aria-pressed="take.id === slot.chosen"
            :data-take="take.id"
            @click="pickTake(take.id)"
          >
            <div v-if="slot.kind !== 'audio'" class="relative aspect-video overflow-hidden rounded-media bg-matte">
              <MediaImage :media-id="take.media_id" :file-hash="take.media_hash" :thumbnail-size="256" :enable-context-menu="false" :draggable="false" container-class="w-full h-full" img-class="object-cover" />
              <div v-if="take.id === slot.chosen" class="pointer-events-none absolute inset-0 rounded-media ring-2 ring-inset ring-selection" />
            </div>
            <div class="mt-1 flex items-baseline gap-1.5 px-0.5">
              <span class="min-w-0 flex-1 truncate text-xs" :class="take.id === slot.chosen ? 'text-content' : 'text-content-secondary'">{{ take.label || take.id }}</span>
              <span v-if="take.duration" class="flex-none font-mono text-[11px] tabular-nums text-content-muted">{{ formatSeconds(take.duration) }}</span>
            </div>
          </button>
        </div>
      </div>

      <div class="divide-y divide-edge-subtle">
        <div v-if="onMain" class="flex items-center justify-between gap-3 py-1.5">
          <span class="text-xs text-content-secondary">Length</span>
          <ScrubValue :model-value="round2(it.duration)" :min="MIN_LENGTH" :max="maxLength" :step="0.05" label="Length" :format="formatSeconds" :non-default="hasChange('trim') || hasChange('length')" @update:model-value="setLength" />
        </div>

        <template v-if="hasTransition">
          <div class="space-y-2 py-2" :class="state.focus === 'transition' ? 'rounded-md bg-selection/10 px-2 -mx-2' : ''" data-testid="production-transition">
            <div class="flex items-center justify-between gap-3">
              <span class="text-xs text-content-secondary">Transition in</span>
              <ScrubValue v-if="transition.kind !== 'cut'" :model-value="round2(transition.duration)" :min="0.05" :max="3" :step="0.05" label="Transition length" :format="formatSeconds" @update:model-value="setTransition(transition.kind, $event)" />
            </div>
            <SegmentedControl :model-value="transition.kind" :options="TRANSITIONS" aria-label="Transition" @update:model-value="setTransition($event as Transition['kind'])" />
          </div>
        </template>

        <template v-if="hasSound">
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Volume</span>
            <ScrubValue :model-value="volume" :min="-40" :max="12" :step="0.5" label="Volume" :format="formatDb" :disabled="muted" :non-default="hasChange('volume')" @update:model-value="setVolume" />
          </div>
          <div v-if="it.kind !== 'audio'" class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Mute</span>
            <Toggle :model-value="muted" label="Mute" @update:model-value="setMute" />
          </div>
        </template>

        <div v-if="it.kind === 'text'" class="space-y-1.5 py-2">
          <label class="block text-xs text-content-secondary" for="production-words">Words</label>
          <textarea
            id="production-words"
            v-model="words"
            rows="3"
            class="w-full resize-y rounded-md bg-field px-2.5 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            data-testid="production-words"
            @input="onWords"
          />
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowUturnLeftIcon, ChatBubbleLeftEllipsisIcon, CheckIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import ScrubValue from '../components/ui/ScrubValue.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import { MediaImage } from '../components/media'
import type { Transition } from './types'
import { MIN_LENGTH, formatClock, formatDb, formatSeconds, itemChanges, itemLabel, lengthEdit, referenceFor, rowsOf, transitionOf, trimLimits } from './timeline'
import { chooseTake, setOverride, undoOverride } from './edits'
import { useEditor } from './useProductionEditor'

const props = defineProps<{ title?: string | null }>()
const emit = defineEmits<{ refer: [reference: ReturnType<typeof referenceFor>] }>()

const TRANSITIONS = [
  { value: 'cut', label: 'Cut' },
  { value: 'dissolve', label: 'Dissolve' },
  { value: 'wipe', label: 'Wipe' },
  { value: 'dip', label: 'Dip' },
]

const editor = useEditor()
const state = editor.state
const it = editor.selectedItem
const round2 = (v: number) => Math.round(v * 100) / 100

const main = computed(() => rowsOf(state.timeline).main)
const onMain = computed(() => !!it.value && main.value.some(m => m.id === it.value!.id))
const hasTransition = computed(() => onMain.value && main.value[0]?.id !== it.value?.id)
const transition = computed(() => (it.value ? transitionOf(it.value) : { kind: 'cut', duration: 0 } as Transition))
const slot = computed(() => {
  const i = it.value
  return i && 'slot' in i && i.slot ? state.timeline?.slots?.[i.slot] || null : null
})
const changes = computed(() => (it.value ? itemChanges(it.value) : []))
const hasChange = (name: string) => changes.value.some(c => c.name === name)
const draftTake = computed(() => {
  const i = it.value
  return i && 'slot' in i && i.slot && state.draft.takes[i.slot] !== undefined ? i.slot : null
})
const maxLength = computed(() => {
  const i = it.value
  if (!i) return 60
  return round2(Math.min(i.duration + trimLimits(i, 'end')[1], Math.max(600, i.duration)))
})
const hasSound = computed(() => {
  const i = it.value
  return !!i && (i.kind === 'audio' || (i.kind === 'clip' && !!i.has_audio && !i.hold))
})
const volume = computed(() => {
  const i = it.value
  if (!i) return 0
  return i.kind === 'audio' ? i.gain_db || 0 : (i.kind === 'clip' ? i.volume_db || 0 : 0)
})
const muted = computed(() => it.value?.kind === 'clip' && !!it.value.mute)

function setLength(want: number) {
  const i = it.value
  if (!i) return
  const { key, value } = lengthEdit(i, want)
  editor.edit(e => setOverride(e, i.id, key, value))
}

function setTransition(kind: Transition['kind'], duration?: number) {
  const i = it.value
  if (!i) return
  const cur = transitionOf(i)
  const d = kind === 'cut' ? 0 : round2(duration ?? (cur.kind !== 'cut' && cur.duration > 0 ? cur.duration : 0.5))
  const tr: Transition = { kind, duration: d }
  if (kind === 'dip') tr.color = cur.color || '#000000'
  editor.edit(e => setOverride(e, i.id, 'transition', tr))
}

function setVolume(db: number) {
  const i = it.value
  if (!i) return
  editor.edit(e => setOverride(e, i.id, i.kind === 'audio' ? 'gain_db' : 'volume_db', round2(db)))
}

function setMute(value: boolean) {
  const i = it.value
  if (!i) return
  editor.edit(e => setOverride(e, i.id, 'mute', value))
}

function pickTake(takeId: string) {
  const s = it.value && 'slot' in it.value ? it.value.slot : null
  if (!s || slot.value?.chosen === takeId) return
  editor.edit(e => chooseTake(e, s, takeId))
}

function undo(keys: readonly string[]) {
  const i = it.value
  if (i) editor.edit(e => undoOverride(e, i.id, keys))
}
function undoTake() {
  const s = draftTake.value
  if (s) editor.edit(e => chooseTake(e, s, undefined))
}

// ---- words ---------------------------------------------------------------------------

const words = ref('')
let wordsTimer: ReturnType<typeof setTimeout> | null = null
let applyWords: (() => void) | null = null
function flushWords() {
  if (wordsTimer) clearTimeout(wordsTimer)
  wordsTimer = null
  const apply = applyWords
  applyWords = null
  apply?.()
}
watch(() => it.value?.id, flushWords)
watch(() => [it.value?.id, it.value?.kind === 'text' ? it.value.text : null] as const, () => {
  // Typing in progress keeps its own words until they are applied.
  if (it.value?.kind === 'text' && !wordsTimer) words.value = it.value.text
}, { immediate: true })
function onWords() {
  const i = it.value
  if (!i || i.kind !== 'text') return
  const value = words.value
  const program = typeof i.base?.text === 'string' ? i.base.text : null
  applyWords = () => editor.edit(e => setOverride(e, i.id, 'text', value === program ? undefined : value))
  if (wordsTimer) clearTimeout(wordsTimer)
  wordsTimer = setTimeout(flushWords, 300)
}
onBeforeUnmount(flushWords)

// ---- refer in chat -------------------------------------------------------------------

const referred = ref(false)
let referredTimer: ReturnType<typeof setTimeout> | null = null
watch(() => it.value?.id, () => { referred.value = false })
function refer() {
  const i = it.value
  if (!i) return
  emit('refer', referenceFor(i, props.title))
  referred.value = true
  if (referredTimer) clearTimeout(referredTimer)
  referredTimer = setTimeout(() => { referred.value = false }, 1600)
}
onBeforeUnmount(() => { if (referredTimer) clearTimeout(referredTimer) })
</script>
