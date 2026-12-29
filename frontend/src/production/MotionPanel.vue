<template>
  <div class="space-y-3" data-testid="production-motion">
    <div class="space-y-1.5">
      <div :class="HEAD">
        <span>Comes in</span>
        <ResetButton :shown="changed" what="Motion" @reset="reset" />
      </div>
      <div class="grid grid-cols-3 gap-1.5" role="group" aria-label="Comes in">
        <button
          v-for="p in ENTERS"
          :key="p.id"
          type="button"
          :class="[CHOICE, enterKind === p.id ? ON : OFF]"
          :aria-pressed="enterKind === p.id"
          :data-enter="p.id"
          @click="setPreset('enter', p.id)"
        >{{ p.label }}</button>
      </div>
      <template v-if="enter">
        <InspectorRow label="Takes" :value="enter.dur" :min="0.1" :max="3" :step="0.05" :format="formatSeconds" @commit="gesture++" @update="setPreset('enter', enter.kind, { dur: round2($event) })" />
        <InspectorRow v-if="enter.kind === 'slide'" label="From">
          <SegmentedControl :model-value="enter.from || 'down'" :options="FROMS" aria-label="Comes in from" @update:model-value="setPreset('enter', 'slide', { from: $event as string })" />
        </InspectorRow>
      </template>
    </div>

    <div class="space-y-1.5">
      <div :class="HEAD"><span>Goes out</span></div>
      <div class="grid grid-cols-3 gap-1.5" role="group" aria-label="Goes out">
        <button
          v-for="p in EXITS"
          :key="p.id"
          type="button"
          :class="[CHOICE, exitKind === p.id ? ON : OFF]"
          :aria-pressed="exitKind === p.id"
          :data-exit="p.id"
          @click="setPreset('exit', p.id)"
        >{{ p.label }}</button>
      </div>
      <template v-if="exit">
        <InspectorRow label="Takes" :value="exit.dur" :min="0.1" :max="3" :step="0.05" :format="formatSeconds" @commit="gesture++" @update="setPreset('exit', exit.kind, { dur: round2($event) })" />
        <InspectorRow v-if="exit.kind === 'slide'" label="Toward">
          <SegmentedControl :model-value="exit.from || 'down'" :options="FROMS" aria-label="Goes out toward" @update:model-value="setPreset('exit', 'slide', { from: $event as string })" />
        </InspectorRow>
      </template>
    </div>

    <!-- Keyframes: one property at a time, each key a time, a value and how it gets there. -->
    <div class="space-y-1.5" data-testid="production-keys">
      <div :class="HEAD"><span>Keyframes</span></div>
      <div class="flex flex-wrap gap-1" role="group" aria-label="What changes">
        <button
          v-for="p in PROPS"
          :key="p.id"
          type="button"
          :class="[CHIP, prop === p.id ? ON : OFF]"
          :aria-pressed="prop === p.id"
          :data-prop="p.id"
          @click="prop = p.id"
        >{{ p.label }}<span v-if="keysOf(p.id).length" class="ml-1 font-mono tabular-nums opacity-70">{{ keysOf(p.id).length }}</span></button>
      </div>
      <div v-for="(k, n) in keys" :key="n" :inert="pending || undefined" class="flex items-center gap-1.5 rounded-md transition-opacity delay-200" :class="[pending ? 'opacity-50' : '', pickedHere.has(n) ? 'bg-selection/15 ring-1 ring-selection/60' : '']" :data-key="n" :data-picked="pickedHere.has(n) || undefined">
        <span class="w-14 flex-none rounded-md bg-field px-1.5 py-1 text-right font-mono text-[11px] tabular-nums text-content-secondary [&>span]:block">
          <ScrubValue :model-value="k[0]" :min="-30" :max="30" :step="1 / 24" :format="formatKeyTime" label="When" @update:model-value="setKey(n, { t: $event })" @commit="settleKey(n)" />
        </span>
        <span class="min-w-0 flex-1 rounded-md bg-field px-1.5 py-1 text-right font-mono text-[11px] tabular-nums text-content [&>span]:block">
          <ScrubValue :model-value="shownValue(k[1])" :min="meta.min" :max="meta.max" :step="meta.step" :format="meta.format" label="Value" @update:model-value="setKey(n, { v: storedValue($event) })" @commit="gesture++" />
        </span>
        <select
          class="h-7 flex-none rounded-md bg-field px-1 text-[11px] text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          :value="k[2]"
          aria-label="How it gets there"
          @change="setKey(n, { e: ($event.target as HTMLSelectElement).value })"
        ><option v-for="e in EASES" :key="e.id" :value="e.id">{{ e.label }}</option></select>
        <IconButton size="sm" title="Take out this keyframe" aria-label="Take out this keyframe" @click="removeKey(n)"><TrashIcon class="h-icon-inline w-icon-inline" /></IconButton>
      </div>
      <InspectorRow v-if="prop === 'reveal'" label="Comes out by">
        <SegmentedControl :model-value="motion?.by || 'letters'" :options="BYS" aria-label="Comes out by" @update:model-value="setBy($event as string)" />
      </InspectorRow>
      <Button variant="secondary" size="sm" class="w-full" data-testid="production-add-key" :disabled="!inside" @click="addKey">Add a keyframe here</Button>
      <Button v-if="hasMusic" variant="secondary" size="sm" class="w-full" data-testid="production-beats" @click="onTheBeats">{{ kicks ? 'Stop kicking on the beats' : 'Kick on the beats' }}</Button>
    </div>
  </div>
</template>

<script setup lang="ts">
// How a drawn element moves: a way in and a way out, each written out as
// ordinary keyframes, and the keyframes of each property by themselves. A key
// changed by hand replaces that property's keys from the program.
import { computed, ref, watch } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import ScrubValue from '../components/ui/ScrubValue.vue'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import ResetButton from './ResetButton.vue'
import InspectorRow from './InspectorRow.vue'
import type { Motion, TextItem } from './types'
import { beatTimes, isBed, itemChanges, formatSeconds, rowsOf } from './timeline'
import { fetchBeats } from './api'
import { setOverride, undoOverride } from './edits'
import { useEditor } from './useProductionEditor'
import type { Key } from './motion'
import { EASES, REVEALS, addedKey, changedKey, listsForPreset, movedKeys, parseRef, refName, removedKeys, type KeyChange, type Preset } from './dopeSheet'

const props = defineProps<{ item: TextItem }>()
const editor = useEditor()
const HEAD = 'flex min-h-6 items-center justify-between text-xs font-semibold text-content'
const CHOICE = 'h-7 truncate rounded-md px-1.5 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11'
const CHIP = 'h-6 rounded-md px-2 text-[11px] transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9'
const ON = 'bg-selection/15 text-content'
const OFF = 'bg-overlay-subtle text-content-secondary hover:text-content'
const ENTERS = [
  { id: 'none', label: 'None' }, { id: 'fade', label: 'Fade' }, { id: 'slide', label: 'Slide' }, { id: 'pop', label: 'Pop' },
  { id: 'blur', label: 'Blur' }, { id: 'spread', label: 'Spread' }, { id: 'wipe', label: 'Wipe' }, { id: 'typewriter', label: 'Type' },
  { id: 'words', label: 'Word by word' }, { id: 'letters', label: 'Letter by letter' }, { id: 'draw', label: 'Draw on' },
]
const EXITS = ENTERS.filter(p => ['none', 'fade', 'slide', 'pop', 'blur', 'spread', 'wipe'].includes(p.id))
const FROMS = [{ value: 'down', label: 'Below' }, { value: 'up', label: 'Above' }, { value: 'left', label: 'Left' }, { value: 'right', label: 'Right' }]
const BYS = [{ value: 'letters', label: 'Letters' }, { value: 'words', label: 'Words' }, { value: 'typewriter', label: 'Typing' }, { value: 'wipe', label: 'Wipe' }]
const pct = (v: number) => `${Math.round(v)}%`
const PROPS = [
  { id: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, scale: 100, format: pct },
  { id: 'x', label: 'Across', min: -100, max: 100, step: 0.5, scale: 100, format: pct },
  { id: 'y', label: 'Up and down', min: -100, max: 100, step: 0.5, scale: 100, format: pct },
  { id: 'scale', label: 'Size', min: 0, max: 500, step: 1, scale: 100, format: pct },
  { id: 'rotation', label: 'Turn', min: -720, max: 720, step: 1, scale: 1, format: (v: number) => `${Math.round(v)}°` },
  { id: 'blur', label: 'Blur', min: 0, max: 100, step: 1, scale: 100, format: pct },
  { id: 'tracking', label: 'Spacing', min: -200, max: 1000, step: 5, scale: 1, format: (v: number) => `${Math.round(v)}` },
  { id: 'reveal', label: 'Comes out', min: 0, max: 100, step: 1, scale: 100, format: pct },
  { id: 'draw', label: 'Draws on', min: 0, max: 100, step: 1, scale: 100, format: pct },
] as const
type PropId = typeof PROPS[number]['id']

// With the keys the draft gives it, as the dope sheet has them.
const live = computed(() => editor.live.value.find(i => i.id === props.item.id) || null)
const motion = computed<Motion | null>(() => live.value?.motion || null)
/** The keys of a way in or out just picked are on their way: those shown are not to be changed. */
const pending = computed(() => !!live.value?.pending?.includes(prop.value))
const enter = computed(() => motion.value?.enter || null)
const exit = computed(() => motion.value?.exit || null)
const enterKind = computed(() => enter.value?.kind || 'none')
const exitKind = computed(() => exit.value?.kind || 'none')
const changed = computed(() => itemChanges(props.item).some(c => c.name === 'motion'))

const prop = ref<PropId>('opacity')
// A key picked on the dope sheet shows here, among its property's keys.
const pickedHere = computed(() => new Set(editor.pickedKeys.value.filter(r => r.id === props.item.id && r.prop === prop.value).map(r => r.i)))
// The names of the picked keys, so another key of the same property counts as a new pick.
watch(() => editor.pickedKeys.value.filter(r => r.id === props.item.id).map(refName).join('\n'), (now, was) => {
  const old = (was || '').split('\n')
  const p = now.split('\n').filter(n => n && !old.includes(n)).map(n => parseRef(n).prop).find(p => PROPS.some(x => x.id === p))
  if (p) prop.value = p as PropId
}, { immediate: true })
// A key pressed alone says it outright, picked already or not.
watch(() => editor.state.pressed, k => { if (k?.id === props.item.id && PROPS.some(x => x.id === k.prop)) prop.value = k.prop as PropId })
const meta = computed(() => PROPS.find(p => p.id === prop.value)!)
const keysOf = (p: string) => (motion.value?.keys?.[p] || []) as Key[]
const keys = computed(() => keysOf(prop.value))
const shownValue = (v: number | string) => Number(v) * meta.value.scale
const storedValue = (v: number) => Math.round((v / meta.value.scale) * 1e4) / 1e4
const formatKeyTime = (v: number) => (v < 0 ? `end ${formatSeconds(-v)}` : formatSeconds(v))
const round2 = (v: number) => Math.round(v * 100) / 100
const fps = computed(() => editor.state.timeline?.fps || 24)
const rel = computed(() => editor.state.t - props.item.start)
const inside = computed(() => rel.value >= -1e-6 && rel.value <= props.item.duration + 1e-6)

function ids() { return editor.selectedItems.value.filter(i => i.kind === 'text' || i.kind === 'graphic').map(i => i.id) }

/** Write the hand's motion of every selected text: `change` over what is changed by hand by now. */
function write(change: (was: Record<string, any>, it: TextItem) => Record<string, any>, group?: string) {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => {
    const it = editor.live.value.find(i => i.id === id) as unknown as TextItem
    const was = (editor.handNow(next, id, 'motion') || {}) as Record<string, any>
    return setOverride(next, id, 'motion', change(JSON.parse(JSON.stringify(was)), it) as any)
  }, e), { group: group && `${all.join()}:motion:${group}`, reveal: all.length > 1 ? null : props.item.id })
}

function setPreset(side: 'enter' | 'exit', kind: string, extra: Record<string, unknown> = {}) {
  const drag = 'dur' in extra ? `${side}:${gesture}` : undefined
  if (!drag || lengthDrag?.of !== drag) lengthDrag = drag ? { of: drag, from: new Map() } : null
  const from = lengthDrag?.from
  write((given, now) => {
    if (from && !from.has(now.id)) from.set(now.id, { was: given, it: now })
    const { was: began, it } = from?.get(now.id) || { was: given, it: now }
    const was = JSON.parse(JSON.stringify(began))
    const same = (p: any) => (p?.kind === kind ? p : {})
    const before = (was[side] !== undefined ? was[side] : it.motion?.[side]) as Preset | null | undefined
    const after = kind === 'none' ? null : { ...same(it.motion?.[side]), ...same(was[side]), ...extra, kind } as Preset
    // What was chosen last is what is seen: keys of the hand at that end make room for it.
    const lists = listsForPreset(it, was.keys || {}, side, before, after, fps.value)
    if (Object.keys(lists).length) was.keys = { ...(was.keys || {}), ...lists }
    if (after && REVEALS.includes(kind)) was.by = kind
    if (side === 'enter') delete was.times
    was[side] = after
    return was
    // How long it takes is one step with the rest of that drag; another one picked is a step of its own.
  }, drag)
}

/** Keys belong to the part in the panel alone, whatever else is selected; those picked stay picked. */
function changeKeys(change: KeyChange, group?: string) {
  const mine = (r: { id: string; prop: string }) => r.id === props.item.id && r.prop === prop.value
  const list = change.lists[props.item.id]?.[prop.value]
  const picks = list && list.length === keys.value.length
    ? editor.pickedKeys.value.map(ref => (mine(ref) ? { ref, key: list[ref.i] } : { ref }))
    : change.picks
  editor.editKeys({ lists: change.lists, picks: picks as KeyChange['picks'] }, { group: group && `${props.item.id}:motion:${group}:${gesture}`, reveal: props.item.id })
}

function setKey(n: number, change: { t?: number; v?: number; e?: string }) {
  if (live.value) changeKeys(changedKey(live.value, prop.value, n, change), change.e == null ? `keys:${prop.value}:${n}` : undefined)
}
/** Each value dragged, typed or stepped is one step to undo, until it is let go of. */
let gesture = 0
/** What a drag of the length of a way in or out began from: every step of it is worked out from there, so out and back is back. */
let lengthDrag: { of: string; from: Map<string, { was: Record<string, any>; it: TextItem }> } | null = null

/** A key let go of at the time of another takes its place. */
function settleKey(n: number) {
  if (live.value) placeKey(n)
  gesture++
}
function placeKey(n: number) {
  if (!live.value) return
  const change = movedKeys([live.value], [{ id: props.item.id, prop: prop.value, i: n }], 0, fps.value)
  if (change.lists[props.item.id]?.[prop.value]?.length !== keys.value.length) changeKeys(change, `keys:${prop.value}:${n}`)
}

function removeKey(n: number) {
  if (!live.value) return
  const mine = (r: { id: string; prop: string }) => r.id === props.item.id && r.prop === prop.value
  const picks = editor.pickedKeys.value.filter(r => !mine(r) || r.i !== n).map(r => ({ ref: mine(r) && r.i > n ? { ...r, i: r.i - 1 } : r }))
  editor.editKeys({ lists: removedKeys([live.value], [{ id: props.item.id, prop: prop.value, i: n }]).lists, picks: picks as KeyChange['picks'] }, { reveal: props.item.id })
}

/** A keyframe at the playhead, at the value the property has there now; the one that is there already is picked. */
function addKey() {
  if (live.value) editor.editKeys(addedKey(live.value, prop.value, rel.value, fps.value), { reveal: props.item.id })
}

// The music's beats: words that kick a little on each, while they are shown.
const hasMusic = computed(() => rowsOf(editor.state.timeline).audio.some(a => isBed(a)))
const kicks = computed(() => ((motion.value?.keys?.scale || []) as Key[]).length >= 4 && ((motion.value?.keys?.scale || []) as Key[]).every(k => k[2] === 'snappy' || k[2] === 'smooth'))
async function onTheBeats() {
  if (kicks.value) {
    editor.editKeys({ lists: { [props.item.id]: { scale: [] } }, picks: [] })
    return
  }
  const doc = editor.state.timeline
  const music = rowsOf(doc).audio.filter(a => isBed(a))
  const got: Record<number, number[]> = {}
  await Promise.all(music.map(async a => { try { got[a.media_id] = await fetchBeats(a.media_id) } catch { /* no beat to kick on */ } }))
  const it = props.item
  const times = beatTimes(doc, got).filter(t => t >= it.start && t < it.start + it.duration)
  const keys: Key[] = []
  for (const t of times) {
    const rel = Math.round((t - it.start) * 1e4) / 1e4
    keys.push([rel, 1.08, 'snappy', 'hand'], [Math.round((rel + 0.25) * 1e4) / 1e4, 1, 'smooth', 'hand'])
  }
  if (keys.length) editor.editKeys({ lists: { [props.item.id]: { scale: keys.slice(0, 400) } }, picks: [] })
}

function setBy(by: string) {
  write(was => ({ ...was, by }))
}

function reset() {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => undoOverride(next, id, ['motion']), e))
}

</script>
