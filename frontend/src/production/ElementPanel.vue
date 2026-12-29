<template>
  <div class="space-y-1" data-testid="production-element" :data-type="el.type">
    <template v-if="el.type === 'shape'">
      <InspectorRow label="Shape">
        <select :class="SELECT" :value="el.shape" aria-label="Shape" @change="set({ shape: ($event.target as HTMLSelectElement).value })">
          <option v-for="o in SHAPES" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </InspectorRow>
      <InspectorRow label="Fill"><PaintPicker small :paint="el.fill ?? '#FFFFFF'" aria-label="Fill" @update="set({ fill: $event })" /></InspectorRow>
      <InspectorRow label="No fill"><Toggle :model-value="el.fill == null" label="No fill" @update:model-value="set({ fill: $event ? false : '#FFFFFF' })" /></InspectorRow>
      <InspectorRow v-if="el.shape === 'rounded'" label="Rounded" :value="Math.round(el.radius * 100)" :min="0" :max="100" :step="1" :format="pct" @update="set({ radius: $event / 100 })" />
      <InspectorRow v-if="el.shape === 'polygon' || el.shape === 'star'" label="Points" :value="el.sides" :min="3" :max="24" :step="1" :format="v => String(Math.round(v))" @update="set({ sides: Math.round($event) })" />
      <TextPart title="Outline" :on="!!el.stroke" @toggle="set({ stroke: $event ? {} : false })">
        <InspectorRow label="Width" :value="thick(el.stroke?.width)" :min="1" :max="40" :step="1" :format="px" @update="set({ stroke: { width: $event / 1000 } })" />
        <InspectorRow label="Color"><PaintPicker small :paint="el.stroke?.paint ?? '#FFFFFF'" aria-label="Outline color" @update="set({ stroke: { paint: $event } })" /></InspectorRow>
      </TextPart>
      <InspectorRow label="Hand-drawn"><Toggle :model-value="el.hand" label="Hand-drawn" @update:model-value="set({ hand: $event })" /></InspectorRow>
    </template>

    <template v-else-if="el.type === 'arrow'">
      <InspectorRow label="Color"><PaintPicker small :paint="el.color" aria-label="Arrow color" @update="set({ color: $event })" /></InspectorRow>
      <InspectorRow label="Width" :value="thick(el.width)" :min="1" :max="40" :step="1" :format="px" @update="set({ width: $event / 1000 })" />
      <InspectorRow label="Curve" :value="Math.round(el.bend * 100)" :min="-100" :max="100" :step="1" :format="pct" :default-value="0" @update="set({ bend: $event / 100 })" />
      <InspectorRow label="Point">
        <select :class="SELECT" :value="el.head" aria-label="Its point" @change="set({ head: ($event.target as HTMLSelectElement).value })">
          <option v-for="o in LINE_ENDS" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </InspectorRow>
      <InspectorRow label="Tail">
        <select :class="SELECT" :value="el.tail" aria-label="Its tail" @change="set({ tail: ($event.target as HTMLSelectElement).value })">
          <option v-for="o in LINE_ENDS" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </InspectorRow>
      <InspectorRow label="Hand-drawn"><Toggle :model-value="el.hand" label="Hand-drawn" @update:model-value="set({ hand: $event })" /></InspectorRow>
      <div class="flex gap-1.5 pt-1">
        <Button variant="secondary" size="sm" class="flex-1" @click="flip">Point the other way</Button>
      </div>
    </template>

    <template v-else-if="el.type === 'callout'">
      <div class="grid grid-cols-3 gap-1.5 pb-1" role="group" aria-label="Kind of callout">
        <button v-for="o in CALLOUTS" :key="o.value" type="button" :class="[CHOICE, el.kind === o.value ? ON : OFF]" :aria-pressed="el.kind === o.value" :data-callout="o.value" @click="set({ kind: o.value })">{{ o.label }}</button>
      </div>
      <InspectorRow v-if="el.kind !== 'spotlight'" label="Color"><PaintPicker small :paint="el.color" aria-label="Callout color" @update="set({ color: $event })" /></InspectorRow>
      <InspectorRow v-if="el.kind !== 'spotlight' && el.kind !== 'highlight'" label="Width" :value="thick(el.width)" :min="1" :max="40" :step="1" :format="px" @update="set({ width: $event / 1000 })" />
      <InspectorRow v-if="el.kind === 'spotlight'" label="Darkness" :value="Math.round(el.dim * 100)" :min="0" :max="100" :step="1" :format="pct" @update="set({ dim: $event / 100 })" />
      <InspectorRow v-if="el.kind === 'circle' || el.kind === 'underline'" label="Hand-drawn"><Toggle :model-value="el.hand" label="Hand-drawn" @update:model-value="set({ hand: $event })" /></InspectorRow>
    </template>

    <template v-else-if="el.type === 'lower_third'">
      <label class="block space-y-1"><span class="text-xs text-content-secondary">Name</span>
        <TypedField :class="INPUT" :of="item.id" :value="el.name" aria-label="Name" @update="set({ name: $event }, true)" /></label>
      <label class="block space-y-1"><span class="text-xs text-content-secondary">What they do</span>
        <TypedField :class="INPUT" :of="item.id" :value="el.role" aria-label="What they do" @update="set({ role: $event }, true)" /></label>
      <InspectorRow label="Accent"><PaintPicker small :paint="el.accent" aria-label="Accent color" @update="set({ accent: $event })" /></InspectorRow>
      <InspectorRow label="Panel"><PaintPicker small :paint="el.panel ?? '#111114'" aria-label="Panel color" @update="set({ panel: $event })" /></InspectorRow>
      <InspectorRow label="No panel"><Toggle :model-value="el.panel == null" label="No panel" @update:model-value="set({ panel: $event ? false : '#111114' })" /></InspectorRow>
      <InspectorRow label="Side">
        <SegmentedControl :model-value="el.side" :options="SIDES" aria-label="Side" @update:model-value="set({ side: $event })" />
      </InspectorRow>
    </template>

    <template v-else-if="el.type === 'icon'">
      <div v-if="!el.svg" class="grid grid-cols-4 gap-1.5 pb-1" role="group" aria-label="Icon">
        <button v-for="n in ICONS" :key="n" type="button" :class="[CHOICE, 'capitalize', el.name === n ? ON : OFF]" :aria-pressed="el.name === n" @click="set({ name: n })">{{ n }}</button>
      </div>
      <InspectorRow label="Color"><PaintPicker small :paint="el.color" aria-label="Icon color" @update="set({ color: $event })" /></InspectorRow>
    </template>

    <template v-else-if="el.type === 'counter'">
      <InspectorRow label="From" :slider="false" :value="el.start" :min="-1e9" :max="1e9" :step="1" :format="num" @update="set({ start: $event })" />
      <InspectorRow label="To" :slider="false" :value="el.end" :min="-1e9" :max="1e9" :step="1" :format="num" @update="set({ end: $event })" />
      <InspectorRow label="Decimals" :value="el.decimals" :min="0" :max="4" :step="1" :format="v => String(Math.round(v))" @update="set({ decimals: Math.round($event) })" />
      <label class="block space-y-1"><span class="text-xs text-content-secondary">Before the number</span>
        <TypedField :class="INPUT" :of="item.id" :value="el.prefix" aria-label="Before the number" @update="set({ prefix: $event }, true)" /></label>
      <label class="block space-y-1"><span class="text-xs text-content-secondary">After the number</span>
        <TypedField :class="INPUT" :of="item.id" :value="el.suffix" aria-label="After the number" @update="set({ suffix: $event }, true)" /></label>
    </template>

    <template v-else-if="el.type === 'progress'">
      <InspectorRow label="Filled" :value="Math.round(el.value * 100)" :min="0" :max="100" :step="1" :format="pct" @update="set({ value: $event / 100 })" />
      <InspectorRow label="Color"><PaintPicker small :paint="el.color" aria-label="Bar color" @update="set({ color: $event })" /></InspectorRow>
      <InspectorRow label="Steps" :value="el.steps" :min="0" :max="20" :step="1" :format="v => (v ? String(Math.round(v)) : 'None')" @update="set({ steps: Math.round($event) })" />
    </template>

    <template v-else-if="el.type === 'captions'">
      <InspectorRow label="Words at a time" :value="el.group" :min="1" :max="12" :step="1" :format="v => String(Math.round(v))" @update="set({ group: Math.round($event) })" />
      <InspectorRow label="Word being said">
        <SegmentedControl :model-value="el.mode" :options="CAPTION_MODES" aria-label="The word being said" @update:model-value="set({ mode: $event })" />
      </InspectorRow>
      <InspectorRow v-if="el.mode !== 'plain'" label="Its color"><PaintPicker small :paint="el.accent" aria-label="Color of the word being said" @update="set({ accent: $event })" /></InspectorRow>
    </template>

    <template v-else-if="el.type === 'program'">
      <div class="text-xs text-content-tertiary">Drawn by its own program{{ el.moving ? `, ${el.rate} times a second` : '' }}.</div>
      <template v-for="(v, k) in el.props" :key="k">
        <InspectorRow v-if="typeof v === 'number'" :label="String(k)" :slider="false" :value="v" :min="-1e6" :max="1e6" :step="Number.isInteger(v) ? 1 : 0.01" :format="num" @update="setProp(String(k), $event)" />
        <InspectorRow v-else-if="typeof v === 'string' && /^#[0-9a-fA-F]{6}$/.test(v)" :label="String(k)"><PaintPicker small :paint="v" :aria-label="String(k)" @update="setProp(String(k), $event)" /></InspectorRow>
        <label v-else-if="typeof v === 'string'" class="block space-y-1"><span class="text-xs text-content-secondary">{{ k }}</span>
          <TypedField :class="INPUT" :of="item.id" :value="v" :aria-label="String(k)" @update="setProp(String(k), $event, true)" /></label>
      </template>
    </template>

    <TextPart v-if="!isWorded(el) && el.type !== 'callout'" title="Glow" :on="!!el.glow" @toggle="set({ glow: $event ? {} : false })">
      <InspectorRow label="Color"><PaintPicker small :paint="el.glow?.color ?? '#FF3FD8'" aria-label="Glow color" @update="set({ glow: { color: $event } })" /></InspectorRow>
      <InspectorRow label="Reach" :value="Math.round((el.glow?.size ?? 0.02) * 1000)" :min="2" :max="150" :step="1" :format="px" @update="set({ glow: { size: $event / 1000 } })" />
    </TextPart>
  </div>
</template>

<script setup lang="ts">
// A graphic's own settings, by kind, in the person's words. Each change is a
// hand edit over what the program set; the server checks it.
import { computed } from 'vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import Button from '../components/ui/Button.vue'
import InspectorRow from './InspectorRow.vue'
import PaintPicker from './PaintPicker.vue'
import TextPart from './TextPart.vue'
import TypedField from './TypedField.vue'
import type { GraphicItem } from './types'
import { setOverride } from './edits'
import { useEditor } from './useProductionEditor'
import { CALLOUTS, CAPTION_MODES, ICONS, LINE_ENDS, SHAPES, isWorded } from './elements'

const props = defineProps<{ item: GraphicItem }>()
const editor = useEditor()
const SELECT = 'h-7 rounded-md bg-field px-1.5 text-xs text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60'
const INPUT = 'h-8 w-full rounded-md bg-field px-2 text-xs text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60'
const CHOICE = 'h-7 truncate rounded-md px-1.5 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11'
const ON = 'bg-selection/15 text-content'
const OFF = 'bg-overlay-subtle text-content-secondary hover:text-content'
const SIDES = [{ value: 'left', label: 'Left' }, { value: 'right', label: 'Right' }]
const el = computed(() => props.item.element)
const pct = (v: number) => `${Math.round(v)}%`
// Widths are shown as pixels of a 1000-pixel-high picture: the same number whatever the video's size.
const thick = (v: number | undefined) => Math.round((v ?? 0.006) * 1000)
const px = (v: number) => `${Math.round(v)}`
const num = (v: number) => (Math.abs(v) >= 1000 ? v.toLocaleString('en-US') : String(Math.round(v * 100) / 100))

const PARTS = new Set(['stroke', 'glow', 'shadow'])
/** Change some settings of every selected graphic of this kind, over what was changed by hand before. */
function set(change: Record<string, unknown>, typing = false) {
  const all = editor.selectedItems.value.filter(i => i.kind === 'graphic' && (i as GraphicItem).element.type === el.value.type).map(i => i.id)
  editor.edit(e => all.reduce((next, id) => {
    const before = { ...(editor.handNow(next, id, 'element') || {}) } as Record<string, any>
    for (const [k, v] of Object.entries(change)) {
      before[k] = PARTS.has(k) && v && typeof v === 'object' ? { ...(before[k] && typeof before[k] === 'object' ? before[k] : {}), ...v } : v
    }
    return setOverride(next, id, 'element', before)
  }, e), { group: `${all.join()}:element:${Object.keys(change).join()}`, reveal: all.length > 1 ? null : props.item.id, typing })
}

function setProp(name: string, value: unknown, typing = false) {
  const now = editor.handNow(editor.state.draft, props.item.id, 'element')?.props as Record<string, unknown> | undefined
  set({ props: { ...(el.value.props || {}), ...(now || {}), [name]: value } }, typing)
}

function flip() {
  set({ start: el.value.end, end: el.value.start })
}
</script>
