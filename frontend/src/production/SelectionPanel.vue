<template>
  <section ref="rootRef" class="space-y-4" :data-testid="only ? 'production-group' : 'production-selection'">
    <template v-if="it">
      <!-- The chip wears the color of the selected block on the strip. -->
      <div v-if="!only" class="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div class="flex min-w-0 flex-[999_1_14rem] items-center gap-2.5">
          <span class="flex h-8 w-8 flex-none items-center justify-center rounded-md bg-selection text-accent-on">
            <component :is="kind.icon" class="h-icon-nav w-icon-nav" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="truncate text-sm font-semibold text-content" :title="itemLabel(it)" data-testid="production-selected-name">{{ itemLabel(it) }}</div>
            <div class="truncate whitespace-nowrap text-xs text-content-tertiary">{{ kind.name }} · <span class="font-mono tabular-nums">{{ formatClock(it.start) }}–{{ formatClock(it.start + it.duration) }}</span></div>
          </div>
          <OverflowButton label="More for this part" data-testid="production-more" @click="openMenu" />
        </div>
        <Button variant="secondary" size="sm" class="flex-[1_0_9rem] gap-1.5" data-testid="production-refer" @click="refer">
          <CheckIcon v-if="referred" class="h-icon-inline w-icon-inline" />
          <ChatBubbleLeftEllipsisIcon v-else class="h-icon-inline w-icon-inline" />
          {{ referred ? 'Added to your message' : 'Refer in chat' }}
        </Button>
      </div>

      <!-- The groups run in as many columns as the panel has room for. -->
      <div :class="only ? '' : 'columns-[15rem] gap-x-10 [&>*]:mb-5 [&>*]:break-inside-avoid'">
        <!-- Takes: pick one. -->
        <div v-if="shows('takes') && slot && slot.takes.length > 1" class="space-y-2">
          <div :class="HEAD">
            <span class="min-w-0 truncate">Takes for {{ itemLabel(it) }}</span>
            <ResetButton :shown="!!draftTake" what="Take" @reset="undoTake" />
          </div>
          <div class="grid grid-cols-2 gap-2" data-testid="production-takes">
            <button
              v-for="(take, n) in slot.takes"
              :key="take.id"
              type="button"
              class="group min-w-0 rounded-md text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
              :aria-pressed="take.id === slot.chosen"
              :data-take="take.id"
              :title="take.label || `Take ${n + 1}`"
              @click="pickTake(take.id)"
            >
              <div v-if="slot.kind !== 'audio'" class="relative aspect-video overflow-hidden rounded-media bg-matte">
                <MediaImage :media-id="take.media_id" :file-hash="take.media_hash" :thumbnail-size="256" :enable-context-menu="false" :draggable="false" container-class="w-full h-full" img-class="object-cover" />
                <div class="pointer-events-none absolute inset-0 rounded-media ring-inset" :class="take.id === slot.chosen ? 'ring-[3px] ring-selection' : 'ring-content/60 group-hover:ring-2'" />
                <span v-if="take.id === slot.chosen" class="absolute right-0 top-0 flex h-5 w-5 items-center justify-center rounded-bl-md bg-selection text-accent-on"><CheckIcon class="h-3 w-3" data-stroke="own" stroke-width="3" /></span>
              </div>
              <div class="flex items-baseline gap-1.5" :class="slot.kind !== 'audio' ? 'mt-1' : ['rounded-md px-2 py-1.5', take.id === slot.chosen ? 'bg-selection/15 ring-2 ring-inset ring-selection' : 'bg-overlay-light group-hover:bg-overlay-strong']">
                <span class="min-w-0 flex-1 truncate text-xs" :class="take.id === slot.chosen ? 'font-medium text-content' : 'text-content-secondary'">{{ take.label || `Take ${n + 1}` }}</span>
                <span v-if="take.duration" class="flex-none font-mono text-[11px] tabular-nums text-content-muted">{{ formatSeconds(take.duration) }}</span>
              </div>
            </button>
          </div>
          <div v-if="shared.length" class="text-xs text-content-tertiary" data-testid="production-shared">Also changes {{ shared.join(', ') }}</div>
        </div>

        <!-- Text -->
        <div v-if="shows('text') && it.kind === 'text'" class="space-y-1" data-testid="production-text">
          <div :class="HEAD">
            <label for="production-words">Words</label>
            <ResetButton :shown="hasChange('text')" what="Words" @reset="undo('text')" />
          </div>
          <textarea
            id="production-words"
            v-model="words"
            rows="3"
            class="w-full resize-y rounded-md bg-field px-2.5 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            data-testid="production-words"
            @input="onWords"
          />
          <InspectorRow label="Length" :slider="false" :value="round2(it.duration)" :min="0.2" :max="round2(Math.max(0.2, (state.timeline?.duration || 0) - it.start))" :step="1 / fps" :format="formatSeconds" :changed="hasChange('start') || hasChange('end')" @update="setTextLength" @reset="undo('start', 'end')" />
          <InspectorRow label="Size" ratio :value="textSize" :min="0.4" :max="3" :step="0.05" :format="formatTimes" :default-value="1" :changed="hasChange('size')" @update="setKey('size', round2($event))" @reset="undo('size')" />
          <InspectorRow label="Fade" :value="textFade" :min="0" :max="2" :step="0.05" :format="formatSeconds" :changed="hasChange('fade')" @update="setKey('fade', round2($event))" @reset="undo('fade')" />
          <InspectorRow v-if="hasChange('position')" label="Place" changed @reset="undo('position')"><span class="text-xs text-content-secondary">Moved by hand</span></InspectorRow>
        </div>

        <!-- Timing -->
        <div v-if="shows('timing') && onMain" data-testid="production-timing">
          <div :class="HEAD">Timing</div>
          <InspectorRow label="Length" :slider="false" :value="round2(it.duration)" :min="minLength" :max="maxLength" :step="1 / fps" :format="formatSeconds" :changed="hasChange('start') || hasChange('end') || hasChange('length')" @update="setLength" @reset="undo('start', 'end', 'length')" />
          <InspectorRow v-if="isClip" label="Speed" ratio :value="speed" :min="0.25" :max="4" :step="0.05" :format="formatTimes" :default-value="1" :changed="hasChange('speed')" @update="setSpeed" @reset="undo('speed')" />
          <div v-if="frozenFor > 0" class="text-xs text-content-tertiary">Last frame held for <span class="font-mono tabular-nums">{{ formatSeconds(frozenFor) }}</span></div>
        </div>

        <!-- Transition in -->
        <div v-if="shows('transition') && hasTransition" class="space-y-1.5 rounded-md" :class="state.focus === 'transition' && !only ? 'bg-selection/15 outline outline-8 outline-selection/15' : ''" data-testid="production-transition">
          <div :class="HEAD">
            <span class="min-w-0 truncate">Transition from {{ previous }}</span>
            <ResetButton :shown="hasChange('transition')" what="Transition" @reset="undo('transition')" />
          </div>
          <SegmentedControl block :model-value="transition.kind" :options="TRANSITIONS" aria-label="Transition" @update:model-value="setTransition($event as Transition['kind'])" />
          <InspectorRow v-if="transition.kind !== 'cut'" label="Length" :value="round2(transition.duration)" :min="0.05" :max="3" :step="0.05" :format="formatSeconds" @update="setTransition(transition.kind, $event)" />
          <div v-if="shortened" class="text-xs text-content-tertiary" data-testid="production-shortened">Shortened to fit: {{ formatSeconds(transition.duration) }} of {{ formatSeconds(shortened) }}</div>
          <div v-else-if="noRoom" class="text-xs text-content-tertiary" data-testid="production-shortened">The shots around it are too short for a {{ noRoom }}.</div>
        </div>

        <!-- Picture -->
        <div v-if="shows('picture') && isPicture" data-testid="production-picture">
          <div :class="HEAD">
            <span>Picture</span>
            <ResetButton :shown="hasChange('framing')" what="Framing" @reset="undo('framing')" />
          </div>
          <InspectorRow label="Framing">
            <SegmentedControl :model-value="framing.mode" :options="FRAMINGS" aria-label="Framing" @update:model-value="setFrame({ mode: $event as 'fit' | 'fill' })" />
          </InspectorRow>
          <InspectorRow label="Zoom" ratio :value="framing.zoom" :min="1" :max="8" :step="0.05" :format="formatTimes" :default-value="1" @update="setFrame({ zoom: round2($event) })" />
        </div>

        <!-- Sound -->
        <div v-if="shows('sound') && hasSound" data-testid="production-sound">
          <div :class="HEAD">Sound</div>
          <InspectorRow label="Volume" :value="volume" :min="-40" :max="12" :step="0.5" :format="formatDb" :disabled="muted" :changed="hasChange('volume')" @update="setVolume" @reset="undo('volume')" />
          <InspectorRow v-if="it.kind !== 'audio'" label="Mute" :changed="hasChange('mute')" @reset="undo('mute')">
            <Toggle :model-value="muted" label="Mute" @update:model-value="setMute" />
          </InspectorRow>
          <template v-if="it.kind === 'audio'">
            <InspectorRow label="Fade in" :value="round2(it.fade_in || 0)" :max="maxFade" :format="formatSeconds" :changed="hasKey('fade_in')" @update="setKey('fade_in', round2($event))" @reset="undoChange(['fade_in'])" />
            <InspectorRow label="Fade out" :value="round2(it.fade_out || 0)" :max="maxFade" :format="formatSeconds" :changed="hasKey('fade_out')" @update="setKey('fade_out', round2($event))" @reset="undoChange(['fade_out'])" />
          </template>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
// The selected item, as an inspector: its picture, its timing, its sound, its
// transition in, or its words. Every change is a hand edit over the program.
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ChatBubbleLeftEllipsisIcon, CheckIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import OverflowButton from '../components/ui/OverflowButton.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import { MediaImage } from '../components/media'
import InspectorRow from './InspectorRow.vue'
import ResetButton from './ResetButton.vue'
import { kindOf } from './kind'
import type { Framing, Override, OverrideKey, PanelGroup, Transition, VisualItem } from './types'
import {
  MIN_LENGTH, askedTransition, formatClock, formatDb, formatSeconds, itemChanges, itemLabel, lengthEdit, planTextTrim, referenceFor, rowsOf, sharesTake,
  transitionOf, trimLimits,
} from './timeline'
import { chooseTake, setOverride, undoOverride } from './edits'
import { useEditor } from './useProductionEditor'

const props = defineProps<{
  title?: string | null
  /** Just one group, without the name: what a value in the bar opens. */
  only?: PanelGroup | null
}>()
const shows = (group: PanelGroup) => !props.only || props.only === group
const emit = defineEmits<{
  refer: [reference: ReturnType<typeof referenceFor>]
  menu: [at: { x: number; y: number; id: string }]
}>()

const HEAD = 'flex min-h-6 items-center justify-between gap-2 text-xs font-semibold text-content'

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
const kind = computed(() => kindOf(state.timeline, it.value))
const previous = computed(() => (index.value > 0 ? itemLabel(main.value[index.value - 1]) : ''))
/** The other shots that play the same clip, by name. */
const shared = computed(() => (it.value ? sharesTake(state.timeline, it.value).map(itemLabel) : []))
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

function setTextLength(want: number) {
  const i = it.value
  const doc = state.timeline
  if (!i || !doc) return
  const { edits } = planTextTrim(i, 'end', want - i.duration, doc.fps, doc.duration)
  if (edits.out_delta !== undefined) setKey('out_delta', edits.out_delta)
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
  if (it.value) editor.pickTake(it.value.id, takeId)
}

function openMenu(e: MouseEvent) {
  const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
  if (it.value) emit('menu', { x: r.left, y: r.bottom + 4, id: it.value.id })
}

const TRIMS = ['in_delta', 'out_delta', 'freeze']
function undoChange(keys: readonly string[]) {
  const i = it.value
  if (!i || !keys.length) return
  const ov = (i.ov || {}) as Record<string, unknown>
  const all = [...keys]
  // With no trim left, the take they were made on goes too.
  if (keys.some(k => TRIMS.includes(k)) && ov.trim_take != null && !TRIMS.some(k => !keys.includes(k) && Number(ov[k]) !== 0 && ov[k] != null)) all.push('trim_take')
  editor.edit(e => undoOverride(e, i.id, all), { reveal: i.id })
}
/** Take the named properties back to what the video's program says. */
function undo(...names: string[]) {
  undoChange(changes.value.filter(c => names.includes(c.name)).flatMap(c => c.keys))
}
function undoTake() {
  const s = draftTake.value
  if (s) editor.edit(e => chooseTake(e, s, undefined))
}

// Picking a transition on the strip brings its group into view.
const rootRef = ref<HTMLElement | null>(null)
watch(() => [state.focus, it.value?.id] as const, async ([focus]) => {
  if (focus !== 'transition' || props.only) return
  await nextTick()
  rootRef.value?.querySelector('[data-testid="production-transition"]')?.scrollIntoView({ block: 'nearest' })
})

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
