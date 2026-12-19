<template>
  <section class="space-y-3" data-testid="production-selection">
    <div v-if="!it" class="text-xs text-content-muted">Select a shot on the timeline to change it.</div>
    <template v-else>
      <div class="flex items-start gap-2">
        <div class="min-w-0 flex-1">
          <div class="truncate text-sm font-medium text-content" :title="itemLabel(it)">{{ itemLabel(it) }}</div>
          <div class="truncate whitespace-nowrap font-mono text-xs tabular-nums text-content-muted">{{ formatClock(it.start) }}–{{ formatClock(it.start + it.duration) }}</div>
        </div>
        <Button variant="secondary" size="sm" class="flex-none gap-1.5" data-testid="production-refer" @click="refer">
          <CheckIcon v-if="referred" class="h-icon-inline w-icon-inline" />
          <ChatBubbleLeftEllipsisIcon v-else class="h-icon-inline w-icon-inline" />
          {{ referred ? 'Added' : 'Refer in chat' }}
        </Button>
        <IconButton v-if="onMain" variant="danger" title="Remove from the video" aria-label="Remove from the video" data-testid="production-remove" @click="editor.remove(it.id)">
          <TrashIcon class="h-icon-nav w-icon-nav" />
        </IconButton>
      </div>

      <!-- What was changed by hand; each goes back to what the video's program says. -->
      <div v-if="changes.length || draftTake" class="space-y-1" data-testid="production-changes">
        <div class="text-[11px] text-content-muted">Changed by hand</div>
        <div class="flex flex-wrap gap-1.5">
          <span v-for="c in changes" :key="c.name" class="inline-flex h-6 items-center gap-1 rounded-md bg-overlay-subtle pl-2 pr-0.5 text-xs text-content coarse:h-11" :data-change="c.name">
            {{ c.label }}
            <button type="button" class="flex h-5 w-5 items-center justify-center rounded text-content-tertiary hover:bg-overlay-medium hover:text-content coarse:h-11 coarse:w-11" :title="`Back to the original ${c.label.toLowerCase()}`" :aria-label="`Back to the original ${c.label.toLowerCase()}`" @click="undoChange(c.keys)">
              <XMarkIcon class="h-3 w-3" />
            </button>
          </span>
          <span v-if="draftTake" class="inline-flex h-6 items-center gap-1 rounded-md bg-overlay-subtle pl-2 pr-0.5 text-xs text-content coarse:h-11" data-change="take">
            Take
            <button type="button" class="flex h-5 w-5 items-center justify-center rounded text-content-tertiary hover:bg-overlay-medium hover:text-content coarse:h-11 coarse:w-11" title="Back to the original take" aria-label="Back to the original take" @click="undoTake">
              <XMarkIcon class="h-3 w-3" />
            </button>
          </span>
        </div>
      </div>

      <!-- The groups run in as many columns as the panel has room for. -->
      <div class="columns-[15rem] gap-x-8 [&>*]:mb-3 [&>*]:break-inside-avoid">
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
              <span class="min-w-0 flex-1 truncate text-xs" :class="take.id === slot.chosen ? 'text-content' : 'text-content-secondary'">{{ take.label || 'Take' }}</span>
              <span v-if="take.duration" class="flex-none font-mono text-[11px] tabular-nums text-content-muted">{{ formatSeconds(take.duration) }}</span>
            </div>
          </button>
        </div>
      </div>

      <!-- Picture -->
      <div v-if="isPicture" class="space-y-1" data-testid="production-picture">
        <div class="text-xs font-semibold text-content-secondary">Picture</div>
        <div class="divide-y divide-edge-subtle">
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Framing</span>
            <SegmentedControl :model-value="framing.mode" :options="FRAMINGS" aria-label="Framing" @update:model-value="setFrame({ mode: $event as 'fit' | 'fill' })" />
          </div>
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Zoom</span>
            <ScrubValue :model-value="framing.zoom" :min="1" :max="8" :step="0.05" label="Zoom" :format="formatTimes" :default-value="1" :non-default="hasChange('framing')" @update:model-value="setFrame({ zoom: round2($event) })" />
          </div>
        </div>
      </div>

      <!-- Timing -->
      <div v-if="onMain" class="space-y-1" data-testid="production-timing">
        <div class="text-xs font-semibold text-content-secondary">Timing</div>
        <div class="divide-y divide-edge-subtle">
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Length</span>
            <ScrubValue :model-value="round2(it.duration)" :min="minLength" :max="maxLength" :step="1 / fps" label="Length" :format="formatSeconds" :non-default="hasChange('start') || hasChange('end') || hasChange('length')" @update:model-value="setLength" />
          </div>
          <div v-if="isClip" class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Speed</span>
            <ScrubValue :model-value="speed" :min="0.25" :max="4" :step="0.05" label="Speed" :format="formatTimes" :default-value="1" :non-default="hasChange('speed')" @update:model-value="setSpeed" />
          </div>
          <div v-if="frozenFor > 0" class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Last frame held</span>
            <span class="font-mono text-xs tabular-nums text-content-secondary">{{ formatSeconds(frozenFor) }}</span>
          </div>
          <div class="flex items-center justify-between gap-3 py-1">
            <span class="text-xs text-content-secondary">Order</span>
            <div class="flex items-center gap-1">
              <Button variant="ghost" size="sm" class="gap-1 !px-2" :disabled="index <= 0" data-testid="production-earlier" @click="move(-1)">
                <ArrowLeftIcon class="h-icon-inline w-icon-inline" /> Move earlier
              </Button>
              <Button variant="ghost" size="sm" class="gap-1 !px-2" :disabled="index < 0 || index >= main.length - 1" data-testid="production-later" @click="move(1)">
                Move later <ArrowRightIcon class="h-icon-inline w-icon-inline" />
              </Button>
            </div>
          </div>
        </div>
      </div>

      <!-- Sound -->
      <div v-if="hasSound" class="space-y-1" data-testid="production-sound">
        <div class="text-xs font-semibold text-content-secondary">Sound</div>
        <div class="divide-y divide-edge-subtle">
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Volume</span>
            <ScrubValue :model-value="volume" :min="-40" :max="12" :step="0.5" label="Volume" :format="formatDb" :disabled="muted" :non-default="hasChange('volume')" @update:model-value="setVolume" />
          </div>
          <div v-if="it.kind !== 'audio'" class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Mute</span>
            <Toggle :model-value="muted" label="Mute" @update:model-value="setMute" />
          </div>
          <template v-if="it.kind === 'audio'">
            <div class="flex items-center justify-between gap-3 py-1.5">
              <span class="text-xs text-content-secondary">Fade in</span>
              <ScrubValue :model-value="round2(it.fade_in || 0)" :min="0" :max="maxFade" :step="0.05" label="Fade in" :format="formatSeconds" :non-default="hasKey('fade_in')" @update:model-value="setKey('fade_in', round2($event))" />
            </div>
            <div class="flex items-center justify-between gap-3 py-1.5">
              <span class="text-xs text-content-secondary">Fade out</span>
              <ScrubValue :model-value="round2(it.fade_out || 0)" :min="0" :max="maxFade" :step="0.05" label="Fade out" :format="formatSeconds" :non-default="hasKey('fade_out')" @update:model-value="setKey('fade_out', round2($event))" />
            </div>
          </template>
        </div>
      </div>

      <!-- Transition in -->
      <div v-if="hasTransition" class="space-y-2 py-1" :class="state.focus === 'transition' ? 'rounded-md bg-selection/10 px-2 -mx-2' : ''" data-testid="production-transition">
        <div class="flex items-center justify-between gap-3">
          <span class="text-xs font-semibold text-content-secondary">Transition in</span>
          <ScrubValue v-if="transition.kind !== 'cut'" :model-value="round2(transition.duration)" :min="0.05" :max="3" :step="0.05" label="Transition length" :format="formatSeconds" :non-default="hasChange('transition')" @update:model-value="setTransition(transition.kind, $event)" />
        </div>
        <SegmentedControl :model-value="transition.kind" :options="TRANSITIONS" aria-label="Transition" @update:model-value="setTransition($event as Transition['kind'])" />
        <div v-if="shortened" class="text-[11px] text-content-muted" data-testid="production-shortened">Shortened to fit: {{ formatSeconds(transition.duration) }} of {{ formatSeconds(shortened) }}</div>
        <div v-else-if="noRoom" class="text-[11px] text-content-muted" data-testid="production-shortened">The shots around it are too short for a {{ noRoom }}.</div>
      </div>

      <!-- Text -->
      <div v-if="it.kind === 'text'" class="space-y-1" data-testid="production-text">
        <div class="space-y-1.5 pb-1">
          <label class="block text-xs font-semibold text-content-secondary" for="production-words">Words</label>
          <textarea
            id="production-words"
            v-model="words"
            rows="3"
            class="w-full resize-y rounded-md bg-field px-2.5 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            data-testid="production-words"
            @input="onWords"
          />
        </div>
        <div class="divide-y divide-edge-subtle">
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Size</span>
            <ScrubValue :model-value="textSize" :min="0.4" :max="3" :step="0.05" label="Size" :format="formatTimes" :default-value="1" :non-default="hasChange('size')" @update:model-value="setKey('size', round2($event))" />
          </div>
          <div class="flex items-center justify-between gap-3 py-1.5">
            <span class="text-xs text-content-secondary">Fade</span>
            <ScrubValue :model-value="textFade" :min="0" :max="2" :step="0.05" label="Fade" :format="formatSeconds" :non-default="hasChange('fade')" @update:model-value="setKey('fade', round2($event))" />
          </div>
        </div>
      </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
// The selected item, as an inspector: its picture, its timing, its sound, its
// transition in, or its words. Every change is a hand edit over the program.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowLeftIcon, ArrowRightIcon, ChatBubbleLeftEllipsisIcon, CheckIcon, TrashIcon, XMarkIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import ScrubValue from '../components/ui/ScrubValue.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import { MediaImage } from '../components/media'
import type { Framing, Override, OverrideKey, Transition, VisualItem } from './types'
import {
  MIN_LENGTH, askedTransition, formatClock, formatDb, formatSeconds, itemChanges, itemLabel, lengthEdit, referenceFor, rowsOf,
  transitionOf, trimLimits,
} from './timeline'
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
const FRAMINGS = [
  { value: 'fill', label: 'Fill' },
  { value: 'fit', label: 'Fit' },
]

const editor = useEditor()
const state = editor.state
const it = editor.selectedItem
const round2 = (v: number) => Math.round(v * 100) / 100
const formatTimes = (v: number) => `${round2(v)}×`
const fps = computed(() => state.timeline?.fps || 24)

const main = computed(() => rowsOf(state.timeline).main)
const index = computed(() => (it.value ? main.value.findIndex(m => m.id === it.value!.id) : -1))
const onMain = computed(() => index.value >= 0)
const hasTransition = computed(() => index.value > 0)
const transition = computed(() => (it.value ? transitionOf(it.value) : { kind: 'cut', duration: 0 } as Transition))
const shortened = computed(() => {
  const tr = transition.value
  return tr.kind !== 'cut' && tr.asked != null && tr.asked > tr.duration + 1e-4 ? tr.asked : 0
})
/** A transition asked for that had no room at all, so the join is a cut. */
const noRoom = computed(() => {
  const i = it.value
  if (!i || transition.value.kind !== 'cut') return ''
  const asked = askedTransition(i)
  return asked.kind !== 'cut' && asked.duration > 0 ? asked.kind : ''
})
const isClip = computed(() => it.value?.kind === 'clip' && !it.value.hold)
const isPicture = computed(() => it.value?.kind === 'clip' || it.value?.kind === 'still')
const slot = computed(() => {
  const i = it.value
  return i && 'slot' in i && i.slot ? state.timeline?.slots?.[i.slot] || null : null
})
const changes = computed(() => (it.value ? itemChanges(it.value) : []))
const hasChange = (name: string) => changes.value.some(c => c.name === name)
const hasKey = (key: string) => changes.value.some(c => (c.keys as string[]).includes(key))
const draftTake = computed(() => {
  const i = it.value
  return i && 'slot' in i && i.slot && state.draft.takes[i.slot] !== undefined ? i.slot : null
})
const minLength = computed(() => round2(Math.min(it.value?.duration || MIN_LENGTH, MIN_LENGTH)))
const maxLength = computed(() => {
  const i = it.value
  if (!i) return 60
  return round2(Math.min(i.duration + trimLimits(i, 'end', fps.value)[1], Math.max(600, i.duration)))
})
const frozenFor = computed(() => (it.value?.kind === 'clip' ? Number(it.value.freeze) || 0 : 0))
const speed = computed(() => round2((it.value as VisualItem | null)?.speed || 1))
const framing = computed(() => {
  const v = it.value as VisualItem | null
  const f = v?.frame || {}
  const hand = v?.ov?.frame || {}
  return { mode: hand.mode || f.mode || 'fill', zoom: round2(hand.zoom ?? f.zoom ?? 1) }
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
const maxFade = computed(() => round2(Math.max(0.05, Math.min(10, (it.value?.duration || 1) / 2))))
const textSize = computed(() => {
  const i = it.value
  if (!i || i.kind !== 'text') return 1
  // The size in effect is a multiplier; a larger number is a size in pixels from before there was one.
  const hand = i.ov?.size
  return round2(hand ?? (i.size != null && i.size <= 3 ? i.size : 1))
})
const textFade = computed(() => {
  const i = it.value
  if (!i || i.kind !== 'text') return 0
  return round2(i.ov?.fade ?? i.fade_in ?? 0)
})

/** One property of the selected item; quick repeats are one step of undo. */
function setKey<K extends OverrideKey>(key: K, value: Override[K]) {
  const i = it.value
  if (!i) return
  editor.edit(e => setOverride(e, i.id, key, value), { group: `${i.id}:${key}`, reveal: i.id })
}

function setLength(want: number) {
  const i = it.value
  if (!i) return
  const edits = lengthEdit(i, want, fps.value)
  const ov = (i.ov || {}) as Record<string, unknown>
  editor.edit(e => {
    let next = e
    for (const [key, value] of Object.entries(edits)) {
      if (key === 'freeze' && !value && ov.freeze == null) continue
      next = setOverride(next, i.id, key as OverrideKey, value as any)
    }
    return next
  }, { group: `${i.id}:length`, reveal: i.id })
}

function setSpeed(v: number) {
  setKey('speed', round2(v))
}

function setFrame(change: Framing) {
  const i = it.value as VisualItem | null
  if (!i) return
  const frame: Framing = { ...(i.ov?.frame || {}), ...change }
  editor.edit(e => setOverride(e, i.id, 'frame', frame), { group: `${i.id}:frame:${Object.keys(change).join()}`, reveal: i.id })
}

function setTransition(kind: Transition['kind'], duration?: number) {
  const i = it.value
  if (!i) return
  const cur = askedTransition(i)
  const lengths = editor.session.transitionLengths
  if (cur.kind !== 'cut' && cur.duration > 0) lengths[i.id] = cur.duration
  // A transition keeps its length through a cut and back.
  const program = (i.base as any)?.transition as Transition | undefined
  const remembered = lengths[i.id] ?? (program && program.kind !== 'cut' ? program.duration : undefined) ?? 0.5
  const d = kind === 'cut' ? 0 : round2(duration ?? (cur.kind !== 'cut' && cur.duration > 0 ? cur.duration : remembered))
  if (kind !== 'cut') lengths[i.id] = d
  const tr: Transition = { kind, duration: d }
  if (kind === 'dip') tr.color = cur.color || '#000000'
  editor.edit(e => setOverride(e, i.id, 'transition', tr), { group: duration != null ? `${i.id}:transition-length` : undefined, reveal: i.id })
}

function setVolume(db: number) {
  const i = it.value
  if (!i) return
  setKey(i.kind === 'audio' ? 'gain_db' : 'volume_db', round2(db))
}

function setMute(value: boolean) {
  setKey('mute', value)
}

function pickTake(takeId: string) {
  const i = it.value
  const s = i && 'slot' in i ? i.slot : null
  if (!i || !s || slot.value?.chosen === takeId) return
  editor.edit(e => chooseTake(e, s, takeId), { reveal: i.id })
}

function move(dir: -1 | 1) {
  const i = it.value
  if (!i || index.value < 0) return
  editor.moveItem(i.id, index.value + dir)
}

const TRIMS = ['in_delta', 'out_delta', 'freeze']
function undoChange(keys: readonly string[]) {
  const i = it.value
  if (!i) return
  const ov = (i.ov || {}) as Record<string, unknown>
  const all = [...keys]
  // With no trim left, the take they were made on goes too.
  if (keys.some(k => TRIMS.includes(k)) && ov.trim_take != null && !TRIMS.some(k => !keys.includes(k) && Number(ov[k]) !== 0 && ov[k] != null)) all.push('trim_take')
  editor.edit(e => undoOverride(e, i.id, all), { reveal: i.id })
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
  applyWords = () => editor.edit(e => setOverride(e, i.id, 'text', value === program ? undefined : value), { group: `${i.id}:text` })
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
