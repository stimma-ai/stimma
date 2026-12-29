<template>
  <div class="space-y-3" data-testid="production-look">
    <!-- Where to start: a look, then every part of it can be changed. -->
    <div class="space-y-1.5">
      <div :class="HEAD">
        <span>Look</span>
        <ResetButton :shown="changed" what="Look" @reset="reset" />
      </div>
      <div class="grid grid-cols-2 gap-1.5" role="group" aria-label="Look">
        <button
          v-for="l in LOOKS"
          :key="l.id"
          type="button"
          :class="[CHOICE, look === l.id ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']"
          :aria-pressed="look === l.id"
          :data-look="l.id"
          @click="setLook(l.id)"
        >{{ l.name }}</button>
      </div>
    </div>

    <template v-if="drawn">
      <!-- Font -->
      <div class="space-y-1.5" data-testid="production-font">
        <div :class="HEAD"><span>Font</span></div>
        <div class="flex flex-wrap gap-1" role="group" aria-label="Kind of font">
          <button
            v-for="r in roles"
            :key="r.id"
            type="button"
            :class="['h-6 rounded-md px-2 text-[11px] transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9', role === r.id ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']"
            :aria-pressed="role === r.id"
            @click="role = r.id"
          >{{ r.name }}</button>
        </div>
        <div class="grid grid-cols-2 gap-1.5" role="group" aria-label="Font">
          <button
            v-for="f in familiesOf(role)"
            :key="f.family"
            type="button"
            :class="['relative h-8 overflow-hidden rounded-md transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11', style.font === f.family ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']"
            :aria-pressed="style.font === f.family"
            :aria-label="f.family"
            :title="f.family"
            :data-font="f.family"
            @click="setStyle({ font: f.family })"
          ><span class="absolute left-1.5 right-0 top-1/2 h-6 -translate-y-1/2" :style="nameStyle(f.family)" aria-hidden="true" /></button>
        </div>
        <InspectorRow label="Weight" :value="style.weight" :min="weights[0]" :max="weights[1]" :step="100" :disabled="weights[0] === weights[1]" :format="weightName" @update="setStyle({ weight: $event })" />
        <div class="flex gap-1.5">
          <button type="button" :class="[CHOICE, 'flex-1', style.italic ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']" :aria-pressed="style.italic" @click="setStyle({ italic: !style.italic })"><span class="italic">Italic</span></button>
          <button type="button" :class="[CHOICE, 'flex-1', style.caps ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']" :aria-pressed="style.caps" @click="setStyle({ caps: !style.caps })">CAPITALS</button>
        </div>
      </div>
    </template>
    <div v-else class="grid grid-cols-3 gap-1.5" role="group" aria-label="Font">
      <button
        v-for="f in OLD_FONTS"
        :key="f.value"
        type="button"
        :class="[CHOICE, oldFont === f.value ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']"
        :aria-pressed="oldFont === f.value"
        :data-font="f.value"
        @click="set('font', f.value)"
      >{{ f.label }}</button>
    </div>

    <!-- Color: a color or a gradient. -->
    <div class="space-y-1.5">
      <div :class="HEAD"><span>Color</span></div>
      <PaintPicker :paint="fill" :gradients="drawn" aria-label="Color" @update="setFill" />
    </div>

    <template v-if="drawn">
      <div class="space-y-0.5" data-testid="production-spacing">
        <InspectorRow label="Letter spacing" :value="style.tracking" :min="-100" :max="400" :step="5" :format="v => `${Math.round(v)}`" :default-value="0" @update="setStyle({ tracking: Math.round($event) })" />
        <InspectorRow label="Line spacing" :value="style.line_height" :min="0.8" :max="2" :step="0.02" :format="formatTimes" :default-value="1.2" @update="setStyle({ line_height: round2($event) })" />
        <InspectorRow label="Line width" :value="Math.round(style.wrap * 100)" :min="20" :max="100" :step="1" :format="formatPercent" @update="setStyle({ wrap: round2($event / 100) })" />
        <InspectorRow label="Align">
          <SegmentedControl :model-value="item.align || 'center'" :options="ALIGNS" aria-label="Align" @update:model-value="setAlign($event as string)" />
        </InspectorRow>
      </div>

      <!-- What sets the words off: each part on or off, with its settings when on. -->
      <TextPart title="Outline" :on="!!style.stroke" @toggle="toggle('stroke', $event)">
        <InspectorRow label="Width" :value="pct(style.stroke?.width)" :min="1" :max="40" :step="1" :format="formatPercent" @update="setPart('stroke', { width: $event / 100 })" />
        <InspectorRow label="Color"><PaintPicker small :paint="style.stroke?.paint ?? 'auto'" :auto="true" :gradients="true" aria-label="Outline color" @update="setPart('stroke', { paint: $event })" /></InspectorRow>
        <InspectorRow label="Behind letters"><Toggle :model-value="!!style.stroke?.behind" label="Outline behind the letters" @update:model-value="setPart('stroke', { behind: $event })" /></InspectorRow>
      </TextPart>
      <TextPart title="Shadow" :on="!!style.shadow" @toggle="toggle('shadow', $event)">
        <InspectorRow label="Softness" :value="pct(style.shadow?.blur)" :min="0" :max="60" :step="1" :format="formatPercent" @update="setPart('shadow', { blur: $event / 100 })" />
        <InspectorRow label="Distance" :value="pct(style.shadow?.y)" :min="-30" :max="30" :step="1" :format="formatPercent" @update="setPart('shadow', { y: $event / 100 })" />
        <InspectorRow label="Strength" :value="pct(style.shadow?.opacity)" :min="0" :max="100" :step="1" :format="formatPercent" @update="setPart('shadow', { opacity: $event / 100 })" />
        <InspectorRow label="Color"><PaintPicker small :paint="style.shadow?.color ?? 'auto'" :auto="true" aria-label="Shadow color" @update="setPart('shadow', { color: $event })" /></InspectorRow>
      </TextPart>
      <TextPart title="Box" :on="!!style.box" @toggle="toggle('box', $event)">
        <InspectorRow label="Color"><PaintPicker small :paint="style.box?.paint ?? 'auto'" :auto="true" :gradients="true" aria-label="Box color" @update="setPart('box', { paint: $event })" /></InspectorRow>
        <InspectorRow label="Strength" :value="pct(style.box?.opacity)" :min="0" :max="100" :step="1" :format="formatPercent" @update="setPart('box', { opacity: $event / 100 })" />
        <InspectorRow label="Room" :value="pct(style.box?.padding)" :min="0" :max="120" :step="1" :format="formatPercent" @update="setPart('box', { padding: $event / 100 })" />
        <InspectorRow label="Rounded" :value="pct(style.box?.radius)" :min="0" :max="100" :step="1" :format="formatPercent" @update="setPart('box', { radius: $event / 100 })" />
        <InspectorRow label="Each line"><Toggle :model-value="!!style.box?.lines" label="A box around each line" @update:model-value="setPart('box', { lines: $event })" /></InspectorRow>
        <InspectorRow label="Cut out letters"><Toggle :model-value="style.knockout" label="Letters cut out of the box" @update:model-value="setStyle({ knockout: $event })" /></InspectorRow>
      </TextPart>
      <TextPart title="Glow" :on="!!style.glow" @toggle="toggle('glow', $event)">
        <InspectorRow label="Color"><PaintPicker small :paint="style.glow?.color ?? '#FF3FD8'" aria-label="Glow color" @update="setPart('glow', { color: $event })" /></InspectorRow>
        <InspectorRow label="Reach" :value="pct(style.glow?.size)" :min="5" :max="150" :step="1" :format="formatPercent" @update="setPart('glow', { size: $event / 100 })" />
        <InspectorRow label="Strength" ratio :value="style.glow?.strength ?? 1.2" :min="0.2" :max="5" :step="0.05" :format="formatTimes" @update="setPart('glow', { strength: round2($event) })" />
      </TextPart>
      <TextPart title="Long shadow" :on="!!style.long_shadow" @toggle="toggle('long_shadow', $event)">
        <InspectorRow label="Length" :value="pct(style.long_shadow?.length)" :min="5" :max="200" :step="1" :format="formatPercent" @update="setPart('long_shadow', { length: $event / 100 })" />
        <InspectorRow label="Direction" :value="style.long_shadow?.angle ?? 45" :min="0" :max="360" :step="5" :format="v => `${Math.round(v)}°`" @update="setPart('long_shadow', { angle: Math.round($event) })" />
        <InspectorRow label="Fades away" :value="pct(style.long_shadow?.fade)" :min="0" :max="100" :step="1" :format="formatPercent" @update="setPart('long_shadow', { fade: $event / 100 })" />
        <InspectorRow label="Color"><PaintPicker small :paint="style.long_shadow?.color ?? 'auto'" :auto="true" aria-label="Long shadow color" @update="setPart('long_shadow', { color: $event })" /></InspectorRow>
      </TextPart>

      <!-- A few words set apart from the rest. -->
      <div class="space-y-1.5" data-testid="production-emphasis">
        <div :class="HEAD"><span>Words that stand out</span></div>
        <div v-for="(e, n) in style.emphasis" :key="n" class="space-y-1 rounded-md bg-overlay-subtle p-1.5">
          <div class="flex items-center gap-1.5">
            <input
              class="h-7 min-w-0 flex-1 rounded-md bg-field px-2 text-xs text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
              :value="e.words"
              aria-label="Words that stand out"
              @change="setEmphasis(n, { words: ($event.target as HTMLInputElement).value })"
            >
            <IconButton size="sm" label="Stop setting these apart" @click="removeEmphasis(n)"><TrashIcon class="h-icon-inline w-icon-inline" /></IconButton>
          </div>
          <div class="flex flex-wrap items-center gap-1">
            <PaintPicker small :paint="e.fill ?? fill" :gradients="true" aria-label="Their color" @update="setEmphasis(n, { fill: $event })" />
            <button type="button" :class="[CHIP, (e.weight ?? 0) > style.weight ? ON : OFF]" @click="setEmphasis(n, { weight: (e.weight ?? 0) > style.weight ? undefined : 900 })">Bolder</button>
            <button type="button" :class="[CHIP, e.italic != null && e.italic !== style.italic ? ON : OFF]" @click="setEmphasis(n, { italic: e.italic != null && e.italic !== style.italic ? undefined : !style.italic })"><span class="italic">Italic</span></button>
            <button type="button" :class="[CHIP, e.highlight ? ON : OFF]" @click="setEmphasis(n, { highlight: e.highlight ? undefined : '#FF4D2E' })">Marker</button>
          </div>
        </div>
        <Button variant="secondary" size="sm" class="w-full" :disabled="!firstWord" @click="addEmphasis">Set a word apart</Button>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
// How the words of a text item are drawn: the look they start from, their font,
// color and spacing, and the outline, shadow, box and glow that set them off.
// Words drawn the older way (videos saved before) offer the older choices until
// one of the new ones is picked.
import { computed, onMounted, ref, watch } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import ResetButton from './ResetButton.vue'
import InspectorRow from './InspectorRow.vue'
import PaintPicker from './PaintPicker.vue'
import TextPart from './TextPart.vue'
import type { Override, Paint, TextEmphasis, TextItem, TextStyle } from './types'
import { itemChanges } from './timeline'
import { setOverride, undoOverride } from './edits'
import { useEditor } from './useProductionEditor'
import { fetchFontCatalog, fontNamesUrl, type FontInfo } from './api'
import { LOOKS, mergeStyle, oldLookStyle, styleLook } from './textStyle'

const props = defineProps<{ item: TextItem }>()
const editor = useEditor()
const HEAD = 'flex min-h-6 items-center justify-between text-xs font-semibold text-content'
const CHOICE = 'h-7 truncate rounded-md px-2 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11'
const CHIP = 'h-6 rounded-md px-2 text-[11px] transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-9'
const ON = 'bg-selection/15 text-content'
const OFF = 'bg-overlay-light text-content-secondary hover:text-content'
const ALIGNS = [{ value: 'left', label: 'Left' }, { value: 'center', label: 'Center' }, { value: 'right', label: 'Right' }]
const OLD_FONTS = [
  { value: 'LiberationSans-Bold', label: 'Sans' },
  { value: 'LiberationSerif-Bold', label: 'Serif' },
  { value: 'LiberationMono-Bold', label: 'Mono' },
  { value: 'Bangers-Regular', label: 'Comic' },
  { value: 'PatrickHand-Regular', label: 'Hand' },
  { value: 'Jua-Regular', label: 'Round' },
]

const fonts = ref<FontInfo[]>([])
onMounted(async () => { try { fonts.value = (await fetchFontCatalog()).fonts } catch { /* the font list waits for the server */ } })

const drawn = computed(() => !!props.item.look_style)
const style = computed<TextStyle>(() => props.item.look_style || oldLookStyle(props.item))
const look = computed(() => styleLook(props.item.look))
const fill = computed<Paint>(() => style.value.fill)
const oldFont = computed(() => props.item.font || 'LiberationSans-Bold')
const changed = computed(() => itemChanges(props.item).some(c => c.name === 'look'))

const roles = computed(() => {
  const seen = new Map<string, string>()
  for (const f of fonts.value) if (!seen.has(f.role)) seen.set(f.role, f.role_name)
  return [...seen].map(([id, name]) => ({ id, name }))
})
const role = ref('sans')
watch(() => [style.value.font, fonts.value.length] as const, () => {
  const f = fonts.value.find(x => x.family === style.value.font)
  if (f) role.value = f.role
}, { immediate: true })
const familiesOf = (r: string) => fonts.value.filter(f => f.role === r)
const weights = computed<[number, number]>(() => fonts.value.find(f => f.family === style.value.font)?.weights ?? [100, 900])
const WEIGHT_NAMES: Record<number, string> = { 100: 'Thin', 200: 'Extra light', 300: 'Light', 400: 'Regular', 500: 'Medium', 600: 'Semibold', 700: 'Bold', 800: 'Extra bold', 900: 'Black', 1000: 'Extra black' }
const weightName = (v: number) => WEIGHT_NAMES[Math.round(v / 100) * 100] || String(Math.round(v))

/** The font's name, set in the font itself: one row of the server's picture of all of them, in the text's color. */
const NAME_ROW = 24
function nameStyle(family: string) {
  const n = Math.max(0, fonts.value.findIndex(f => f.family === family))
  const url = `url("${fontNamesUrl()}")`
  const size = `${NAME_ROW * 9}px auto`
  const at = `0 ${-n * NAME_ROW}px`
  return { backgroundColor: 'currentColor', maskImage: url, WebkitMaskImage: url, maskRepeat: 'no-repeat', WebkitMaskRepeat: 'no-repeat',
    maskSize: size, WebkitMaskSize: size, maskPosition: at, WebkitMaskPosition: at } as Record<string, string>
}

const round2 = (v: number) => Math.round(v * 100) / 100
const pct = (v: number | undefined | null) => Math.round((v ?? 0) * 100)
const formatPercent = (v: number) => `${Math.round(v)}%`
const formatTimes = (v: number) => `${v.toFixed(2).replace(/\.?0+$/, '')}×`
const firstWord = computed(() => (props.item.text || '').split(/\s+/).find(w => w.length > 2) || '')

function ids() { return editor.selectedItems.value.filter(i => (i.kind === 'text' || i.kind === 'graphic') && !!(i as any).look_style === !!props.item.look_style).map(i => i.id) }
function one(id: string) { return editor.selectedItems.value.find(i => i.id === id) as TextItem | undefined }

function set<K extends 'look' | 'font' | 'color'>(key: K, value: Override[K]) {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => setOverride(next, id, key, value), e), { group: `${all.join()}:${key}`, reveal: all.length > 1 ? null : props.item.id })
}

/** A look picked by hand starts over from it: the settings changed by hand go. */
function setLook(id: string) {
  const all = ids()
  editor.edit(e => all.reduce((next, i) => setOverride(setOverride(setOverride(setOverride(next, i, 'style', undefined), i, 'color', undefined), i, 'font', undefined), i, 'look', id), e),
    { group: `${all.join()}:look`, reveal: all.length > 1 ? null : props.item.id })
}

/** Change some settings of every selected text, over what was changed by hand before. */
function setStyle(change: Partial<TextStyle>, group?: string) {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => {
    const it = one(id)
    const before = ((it?.ov as Override | undefined)?.style || {}) as Partial<TextStyle>
    return setOverride(next, id, 'style', mergeStyle(before, change))
  }, e), { group: group || `${all.join()}:style:${Object.keys(change).join()}`, reveal: all.length > 1 ? null : props.item.id })
}

function setFill(p: Paint) {
  if (!drawn.value && typeof p === 'string') set('color', p)
  else setStyle({ fill: p })
}

function setAlign(value: string) {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => setOverride(next, id, 'align', value as Override['align']), e), { group: `${all.join()}:align`, reveal: all.length > 1 ? null : props.item.id })
}

type PartName = 'stroke' | 'shadow' | 'box' | 'glow' | 'long_shadow'
function toggle(name: PartName, on: boolean) {
  setStyle({ [name]: on ? {} : false } as any)
}
function setPart(name: PartName, change: Record<string, unknown>) {
  setStyle({ [name]: change } as any, `${ids().join()}:${name}:${Object.keys(change).join()}`)
}

function setEmphasis(n: number, change: Partial<TextEmphasis>) {
  const list = style.value.emphasis.map(e => ({ ...e }))
  const next = { ...list[n], ...change }
  for (const k of Object.keys(change) as (keyof TextEmphasis)[]) if (change[k] === undefined) delete next[k]
  if (!next.words?.trim()) list.splice(n, 1)
  else list[n] = next
  setStyle({ emphasis: list })
}
function addEmphasis() {
  setStyle({ emphasis: [...style.value.emphasis, { words: firstWord.value, fill: '#FFD84D' }] })
}
function removeEmphasis(n: number) {
  setStyle({ emphasis: style.value.emphasis.filter((_, i) => i !== n) })
}

function reset() {
  const all = ids()
  editor.edit(e => all.reduce((next, id) => undoOverride(next, id, ['look', 'font', 'color', 'style', 'align']), e))
}
</script>
