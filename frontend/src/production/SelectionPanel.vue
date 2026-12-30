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
            <template v-if="many">
              <div class="truncate text-sm font-semibold text-content" data-testid="production-selected-name">{{ severalLabel(state.timeline, editor.selectedItems.value) }}</div>
              <div class="truncate whitespace-nowrap text-xs text-content-tertiary">{{ targets.length === editor.selectedItems.value.length ? 'Changes go to all of them' : `Changes go to the ${isLayer(it) ? 'pictures' : 'text and graphics'}` }}</div>
            </template>
            <template v-else>
              <div class="truncate text-sm font-semibold text-content" :title="itemLabel(it)" data-testid="production-selected-name">{{ itemLabel(it) }}</div>
              <div class="truncate whitespace-nowrap text-xs text-content-tertiary">{{ kind.name }} · <span class="font-mono tabular-nums">{{ formatClock(it.start) }}–{{ formatClock(it.start + it.duration) }}</span></div>
            </template>
          </div>
          <OverflowButton label="More for this part" data-testid="production-more" @click="openMenu" />
        </div>
        <Button v-if="!many" variant="secondary" size="sm" class="flex-[1_0_9rem] gap-1.5" data-testid="production-refer" @click="refer">
          <CheckIcon v-if="referred" class="h-icon-inline w-icon-inline" />
          <ChatBubbleLeftEllipsisIcon v-else class="h-icon-inline w-icon-inline" />
          {{ referred ? 'Added to your message' : 'Refer in chat' }}
        </Button>
      </div>

      <!-- The groups run in as many columns as the panel has room for. -->
      <div :class="only ? '' : 'columns-[15rem] gap-x-10 [&>*]:mb-5 [&>*]:break-inside-avoid'">
        <!-- Takes: pick one. -->
        <div v-if="!many && shows('takes') && slot && slot.takes.length > 1" class="space-y-2">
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
              @pointerenter="slot.kind !== 'audio' && editor.peekAt(take, $event)"
              @pointerleave="editor.peekAt(null)"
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

        <!-- Several are moved and sized on the picture; here that is taken back, for all of them. -->
        <InspectorRow v-if="many && shows(layer ? 'picture' : 'text') && placedByHand.length" label="Size and place" changed data-testid="production-placed" @reset="resetPlaces"><span class="text-xs text-content-secondary">Changed by hand</span></InspectorRow>

        <div v-if="partOf && !many" class="flex min-h-6 items-center gap-1.5" data-testid="production-part-of">
          <span class="min-w-0 flex-1 truncate text-xs text-content-tertiary">Part of the {{ partOf.toLowerCase() }}</span>
          <IconButton size="sm" :label="`Remove the whole ${partOf.toLowerCase()}`" data-testid="production-remove-template" @click="editor.removeTemplate(templateOf!.id)"><TrashIcon class="h-icon-inline w-icon-inline" /></IconButton>
        </div>

        <!-- A graphic: its own settings, its words' look when it has words, and how it moves. -->
        <div v-if="shows('text') && it.kind === 'graphic'" class="space-y-1" data-testid="production-graphic">
          <ElementPanel :item="it" />
          <TextLook v-if="it.look_style" :item="(it as any)" class="pt-2" />
          <InspectorRow label="Length" :slider="false" :value="round2(it.duration)" :min="0.2" :max="round2(Math.max(0.2, (state.timeline?.duration || 0) - it.start))" :step="1 / fps" :format="formatSeconds" :changed="hasChange('start') || hasChange('end')" @update="setTextLength" @reset="undo('start', 'end')" />
          <!-- Pulled to its size on the picture. -->
          <InspectorRow v-if="!many && (hasChange('size') || pulledBox)" label="Size" changed @reset="resetSize"><span class="text-xs text-content-secondary">Resized by hand</span></InspectorRow>
          <InspectorRow v-if="!many && movedEnds" label="Ends" changed @reset="resetElement('start', 'end')"><span class="text-xs text-content-secondary">Moved by hand</span></InspectorRow>
          <InspectorRow v-if="!many && hasChange('position')" label="Place" changed @reset="undo('position')"><span class="text-xs text-content-secondary">Moved by hand</span></InspectorRow>
          <Button v-if="alike && !many" variant="secondary" size="sm" class="!mt-2 w-full" data-testid="production-match" @click="editor.matchTexts(it.id)">{{ alike }}</Button>
          <MotionPanel :item="(it as any)" class="pt-3" />
        </div>

        <!-- Text -->
        <div v-if="shows('text') && it.kind === 'text'" class="space-y-1" data-testid="production-text">
          <template v-if="!noWords && !many">
            <div :class="HEAD">
              <span>Words</span>
              <ResetButton :shown="hasChange('text')" what="Words" @reset="undo('text')" />
            </div>
            <WordsField :item="it" />
          </template>
          <TextLook :item="it" class="pb-1" :class="noWords ? '' : 'pt-2'" />
          <InspectorRow label="Length" :slider="false" :value="round2(it.duration)" :min="0.2" :max="round2(Math.max(0.2, (state.timeline?.duration || 0) - it.start))" :step="1 / fps" :format="formatSeconds" :changed="hasChange('start') || hasChange('end')" @update="setTextLength" @reset="undo('start', 'end')" />
          <InspectorRow v-if="!many && hasChange('size')" label="Size" changed @reset="resetSize"><span class="text-xs text-content-secondary">Resized by hand</span></InspectorRow>
          <InspectorRow v-if="fades" label="Fade" :value="textFade" :min="0" :max="2" :step="0.05" :format="formatSeconds" :changed="hasChange('fade')" @update="setKey('fade', round2($event))" @reset="undo('fade')" />
          <InspectorRow v-if="!many && hasChange('position')" label="Place" changed @reset="undo('position')"><span class="text-xs text-content-secondary">Moved by hand</span></InspectorRow>
          <Button v-if="alike && !many" variant="secondary" size="sm" class="!mt-2 w-full" data-testid="production-match" @click="editor.matchTexts(it.id)">{{ alike }}</Button>
          <MotionPanel :item="it" class="pt-3" />
        </div>

        <!-- Timing -->
        <div v-if="shows('timing') && onMain" data-testid="production-timing">
          <div v-if="!only" :class="HEAD">Timing</div>
          <ClipWindow v-if="!many && isClip && (it as VisualItem).media_duration" :item="it as VisualItem" class="pb-1.5" />
          <InspectorRow label="Length" :slider="false" :value="round2(it.duration)" :min="minLength" :max="maxLength" :step="1 / fps" :format="formatSeconds" :changed="hasChange('start') || hasChange('end') || hasChange('length')" @update="setLength" @reset="undo('start', 'end', 'length')" />
          <InspectorRow v-if="it.kind === 'card'" label="Color" :changed="hasChange('look')" @reset="undo('look')">
            <input type="color" class="h-7 w-12 cursor-pointer rounded-md border border-edge-strong bg-transparent p-0.5 coarse:h-11" aria-label="Color" :value="it.color.toLowerCase()" @input="setCardColor(($event.target as HTMLInputElement).value)">
          </InspectorRow>
          <InspectorRow v-if="isClip" label="Speed" ratio :value="speed" :min="0.25" :max="4" :step="0.05" :format="formatTimes" :default-value="1" :changed="hasChange('speed')" @update="setSpeed" @reset="undoSpeed" />
          <div v-if="frozenFor > 0" class="text-xs text-content-tertiary">Last frame held for <span class="font-mono tabular-nums">{{ formatSeconds(frozenFor) }}</span></div>
        </div>

        <!-- Transition in -->
        <div v-if="shows('transition') && hasTransition" class="space-y-1.5 rounded-md" :class="state.focus === 'transition' && !only ? 'bg-selection/15 outline outline-8 outline-selection/15' : ''" data-testid="production-transition">
          <div :class="HEAD">
            <span class="min-w-0 truncate">{{ many ? 'Transition into each' : `Transition from ${previous}` }}</span>
            <ResetButton :shown="hasChange('transition')" what="Transition" @reset="undo('transition')" />
          </div>
          <SegmentedControl block :model-value="transition.kind" :options="TRANSITIONS" aria-label="Transition" @update:model-value="setTransition($event as Transition['kind'])" />
          <InspectorRow v-if="transition.kind !== 'cut'" label="Length" :value="round2(transition.duration)" :min="0.05" :max="3" :step="0.05" :format="formatSeconds" @update="setTransition(transition.kind, $event)" />
          <div v-if="shortened" class="text-xs text-content-tertiary" data-testid="production-shortened">Shortened to fit: {{ formatSeconds(transition.duration) }} of {{ formatSeconds(shortened) }}</div>
          <div v-else-if="noRoom" class="text-xs text-content-tertiary" data-testid="production-shortened">The shots around it are too short for a {{ noRoom }}.</div>
        </div>

        <!-- Where a picture on top is, and when -->
        <div v-if="shows('picture') && !many && layer" class="space-y-1" data-testid="production-layer">
          <div :class="HEAD">
            <span>Place</span>
            <ResetButton :shown="hasChange('position') && !layer.added" what="Place" @reset="undo('position')" />
          </div>
          <div class="grid grid-cols-3 gap-1.5" role="group" aria-label="Place">
            <button v-for="c in PLACES" :key="c.value" type="button" :class="[CHOICE, 'bg-overlay-subtle text-content-secondary hover:text-content']" @click="setPlace(c.value)">{{ c.label }}</button>
          </div>
          <InspectorRow label="Opacity" :value="Math.round((layer.opacity ?? 1) * 100)" :min="0" :max="100" :step="1" :format="formatPercent" :changed="hasChange('opacity')" @update="setKey('opacity', round2($event / 100))" @reset="undo('opacity')" />
          <InspectorRow v-if="layer.added" label="Shown over">
            <SegmentedControl :model-value="layer.through ? 'all' : 'one'" :options="SPANS" aria-label="Shown over" @update:model-value="($event === 'all') !== !!layer!.through && editor.layerThrough(layer!.id, $event === 'all')" />
          </InspectorRow>
        </div>

        <!-- Picture -->
        <div v-if="shows('picture') && isPicture && !layer" data-testid="production-picture">
          <div :class="HEAD">
            <span>Picture</span>
            <ResetButton :shown="hasChange('framing')" what="Framing" @reset="undo('framing')" />
          </div>
          <InspectorRow label="Framing">
            <SegmentedControl :model-value="framing.mode" :options="FRAMINGS" aria-label="Framing" @update:model-value="setFrame({ mode: $event as 'fit' | 'fill' })" />
          </InspectorRow>
          <InspectorRow label="Zoom" ratio :value="framing.zoom" :min="1" :max="8" :step="0.05" :format="formatTimes" :default-value="1" @update="setFrame({ zoom: round2($event) })" />
          <template v-if="onMain">
            <div :class="HEAD" class="!mt-2">
              <span>Movement</span>
              <ResetButton :shown="hasChange('move')" what="Movement" @reset="undo('move')" />
            </div>
            <div class="grid grid-cols-3 gap-1.5" role="group" aria-label="Movement">
              <button v-for="m in MOVES" :key="m.value" type="button" :class="[CHOICE, move.kind === m.value ? 'bg-selection/15 text-content' : 'bg-overlay-subtle text-content-secondary hover:text-content']" :aria-pressed="move.kind === m.value" @click="setMove({ kind: m.value })">{{ m.label }}</button>
            </div>
            <InspectorRow v-if="move.kind !== 'none'" label="How far" :value="Math.round(move.amount * 100)" :min="2" :max="100" :step="1" :format="v => `${Math.round(v)}%`" :default-value="15" @update="setMove({ amount: round2($event / 100) })" />
          </template>
        </div>

        <!-- Color -->
        <div v-if="shows('color') && isPicture" data-testid="production-color">
          <div :class="HEAD">
            <span>Color</span>
            <ResetButton :shown="hasChange('color')" what="Color" @reset="undo('color')" />
          </div>
          <InspectorRow v-for="a in ADJUSTMENTS" :key="a.key" :label="a.label" :value="Math.round((adjust[a.key] || 0) * 100)" :min="-100" :max="100" :step="1" :format="v => (v > 0 ? `+${Math.round(v)}` : String(Math.round(v)))" :default-value="0" @update="setAdjust(a.key, $event / 100)" />
          <Button v-if="!many && onMain && colorsDiffer" variant="secondary" size="sm" class="!mt-2 w-full" data-testid="production-color-all" @click="colorAll">Use for all shots</Button>
        </div>

        <div v-if="shows('words') && !many && it.kind === 'audio' && isSpoken(it)" class="space-y-1">
          <div :class="HEAD">Spoken words</div>
          <SpokenField :item="it" @ask="emit('refer', { ...referenceFor(it, title), ask: $event })" />
        </div>

        <!-- Sound -->
        <div v-if="shows('sound') && hasSound" data-testid="production-sound">
          <div :class="HEAD">Sound</div>
          <InspectorRow label="Volume" :value="volume" :min="-40" :max="12" :step="0.5" :format="formatDb" :disabled="muted" :changed="hasChange('volume')" @update="setVolume" @reset="undo('volume')" />
          <InspectorRow label="Mute" :changed="hasChange('mute')" @reset="undo('mute')">
            <Toggle :model-value="muted" label="Mute" @update:model-value="setMute" />
          </InspectorRow>
          <template v-if="it.kind === 'audio'">
            <ClipWindow v-if="!many && (it.media_duration || 0) > it.duration + 0.3" :item="it" class="py-1.5" />
            <InspectorRow label="Fade in" :value="round2(it.fade_in || 0)" :max="maxFade" :format="formatSeconds" :changed="hasKey('fade_in')" @update="setKey('fade_in', round2($event))" @reset="undoChange(['fade_in'])" />
            <InspectorRow label="Fade out" :value="round2(it.fade_out || 0)" :max="maxFade" :format="formatSeconds" :changed="hasKey('fade_out')" @update="setKey('fade_out', round2($event))" @reset="undoChange(['fade_out'])" />
            <InspectorRow v-if="speechBeside" label="Lower under speech" :changed="hasKey('duck')" data-testid="production-duck" @reset="undoChange(['duck'])">
              <Toggle :model-value="ducked" label="Lower under speech" @update:model-value="setKey('duck', $event ? -12 : 0)" />
            </InspectorRow>
            <Button v-if="!many && repeatsToEnd(state.timeline, it)" variant="secondary" size="sm" class="!mt-2 w-full" data-testid="production-repeat" @click="editor.repeatToEnd(it.id)">Repeat to the end of the video</Button>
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
import { ChatBubbleLeftEllipsisIcon, CheckIcon, TrashIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import OverflowButton from '../components/ui/OverflowButton.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import { MediaImage } from '../components/media'
import InspectorRow from './InspectorRow.vue'
import ClipWindow from './ClipWindow.vue'
import SpokenField from './SpokenField.vue'
import WordsField from './WordsField.vue'
import TextLook from './TextLook.vue'
import MotionPanel from './MotionPanel.vue'
import ElementPanel from './ElementPanel.vue'
import { TEMPLATE_NAMES, severalLabel } from './elements'
import { withoutSize } from './group'
import ResetButton from './ResetButton.vue'
import { kindOf } from './kind'
import { tabOf, type PanelTab } from './panelTabs'
import type { Adjust, Edits, Framing, Move, Override, OverrideKey, PanelGroup, TimelineItem, Transition, VisualItem } from './types'
import {
  MIN_LENGTH, MOVE_AMOUNT, askedTransition, clipRoom, isCaptions, isLayer, isSpoken, formatClock, formatDb, formatSeconds, itemChanges, itemLabel, lengthEdit, planTextTrim, referenceFor, rowsOf, sharesTake, speedEdit,
  transitionOf, trimLimits,
} from './timeline'
import { chooseTake, setOverride, undoOverride } from './edits'
import { NEW_PLACE, cornerPlace, repeatsToEnd, unlikeCaptions, unlikeTexts } from './adding'
import { stillShown } from './stillShown'
import { useEditor } from './useProductionEditor'

const props = defineProps<{
  title?: string | null
  /** Just one group, without the name: what a value in the bar opens. */
  only?: PanelGroup | null
  /** The tab of the panel this is. */
  tab?: PanelTab
  /** The words are typed elsewhere. */
  noWords?: boolean
}>()
/** The template it is a part of (an opening title, a quote...). */
const templateOf = computed(() => editor.selectedItem.value?.template ?? null)
const partOf = computed(() => {
  const t = templateOf.value
  return t?.name ? TEMPLATE_NAMES[t.name] || 'Template' : ''
})
const shows = (group: PanelGroup) => (props.only ? props.only === group : !props.tab || tabOf(editor.selectedItem.value, group) === props.tab)
const emit = defineEmits<{
  refer: [reference: ReturnType<typeof referenceFor> & { ask?: string }]
  menu: [at: { x: number; y: number; id: string }]
}>()

const HEAD = 'flex min-h-6 items-center justify-between gap-2 text-xs font-semibold text-content'

const TRANSITIONS = [
  { value: 'cut', label: 'Cut' },
  { value: 'dissolve', label: 'Dissolve' },
  { value: 'wipe', label: 'Wipe' },
  { value: 'dip', label: 'Dip' },
]
const MOVES = [
  { value: 'none', label: 'None' },
  { value: 'in', label: 'Zoom in' },
  { value: 'out', label: 'Zoom out' },
  { value: 'left', label: 'Pan left' },
  { value: 'right', label: 'Pan right' },
] as const
const ADJUSTMENTS = [
  { key: 'brightness', label: 'Brightness' },
  { key: 'contrast', label: 'Contrast' },
  { key: 'saturation', label: 'Saturation' },
  { key: 'warmth', label: 'Warmth' },
] as const
const PLACES = [
  { value: 'top-left', label: 'Top left' },
  { value: 'top-right', label: 'Top right' },
  { value: 'full', label: 'Whole frame' },
  { value: 'bottom-left', label: 'Bottom left' },
  { value: 'bottom-right', label: 'Bottom right' },
  { value: 'center', label: 'Center' },
] as const
const SPANS = [
  { value: 'one', label: 'This shot' },
  { value: 'all', label: 'Whole video' },
]
const formatPercent = (v: number) => `${Math.round(v)}%`
const CHOICE = 'h-7 truncate rounded-md px-2 text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-11'
const FRAMINGS = [
  { value: 'fill', label: 'Fill' },
  { value: 'fit', label: 'Fit' },
]

const editor = useEditor()
const state = editor.state
const it = editor.selectedItem
/** What the settings shown are for: of several, those on the same track as the one the panel is about. */
const targets = computed(() => editor.selectedItems.value.filter(i => i.track === it.value?.track))
const many = computed(() => editor.selectedItems.value.length > 1)
/** One change to every selected part it makes sense for, as one gesture. */
function editAll(change: (e: Edits, i: TimelineItem) => Edits, opts: { group?: string; fits?: (i: TimelineItem) => boolean } = {}) {
  const i = it.value
  if (!i) return
  const all = targets.value.filter(t => !opts.fits || opts.fits(t))
  editor.edit(e => all.reduce(change, e), { group: opts.group && `${all.map(t => t.id).join()}:${opts.group}`, reveal: many.value ? null : i.id })
}
const hasClipSound = (i: TimelineItem) => i.kind === 'clip' && !!i.has_audio && !i.hold
/** Which parts a property is for, when several are selected. */
const FITS: Partial<Record<OverrideKey, (i: TimelineItem) => boolean>> = {
  speed: i => i.kind === 'clip' && !i.hold,
  volume_db: hasClipSound,
  mute: i => i.kind === 'audio' || hasClipSound(i),
}
const round2 = (v: number) => Math.round(v * 100) / 100
const formatTimes = (v: number) => `${round2(v)}×`
const fps = computed(() => state.timeline?.fps || 24)

const main = computed(() => rowsOf(state.timeline).main)
const index = computed(() => (it.value ? main.value.findIndex(m => m.id === it.value!.id) : -1))
const onMain = computed(() => index.value >= 0)
const hasTransition = computed(() => index.value > 0 || (many.value && onMain.value))
/** Whose transition is shown: of several, the first that comes after a shot. */
const joined = computed(() => (many.value ? targets.value.find(t => t.id !== main.value[0]?.id) || null : it.value))
const transition = computed(() => (joined.value ? transitionOf(joined.value) : { kind: 'cut', duration: 0 } as Transition))
const shortened = computed(() => {
  const tr = transition.value
  return tr.kind !== 'cut' && tr.asked != null && tr.asked > tr.duration + 1e-4 ? tr.asked : 0
})
/** A transition asked for that had no room at all, so the join is a cut. */
const noRoom = computed(() => {
  const i = joined.value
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
  return !!i && (i.kind === 'audio' || hasClipSound(i))
})
const volume = computed(() => {
  const i = it.value
  if (!i) return 0
  return i.kind === 'audio' ? i.gain_db || 0 : (i.kind === 'clip' ? i.volume_db || 0 : 0)
})
const muted = computed(() => (it.value?.kind === 'clip' || it.value?.kind === 'audio') && !!it.value.mute)
/** The music goes down while somebody speaks: set by hand, or made that way. */
const ducked = computed(() => it.value?.kind === 'audio' && (it.value.ov?.duck != null ? it.value.ov.duck < 0 : it.value.envelope.some(p => p.db < -1)))
/** Something to go down for: a long sound with shorter ones, or shots with sound, beside it. */
const speechBeside = computed(() => {
  const i = it.value
  if (i?.kind !== 'audio' || (i.media_duration || 0) < 8) return false
  const rows = rowsOf(state.timeline)
  return ducked.value || rows.audio.some(a => a.slot !== i.slot && (a.media_duration || 0) < 20) || rows.main.some(hasClipSound)
})
const maxFade = computed(() => round2(Math.max(0.05, Math.min(10, (it.value?.duration || 1) / 2))))
/** Offered while other words of the same kind look different. */
const alike = computed(() => {
  const i = it.value
  if (isCaptions(i)) return unlikeCaptions(state.timeline, i).length ? 'Make all captions look like this' : ''
  if (!i || i.kind !== 'text' || !unlikeTexts(state.timeline, i).length) return ''
  return `Make all ${i.style === 'title' ? 'titles' : i.style === 'label' ? 'labels' : 'captions'} look like this`
})
const textFade = computed(() => {
  const i = it.value
  if (!i || i.kind !== 'text') return 0
  return round2(i.ov?.fade ?? i.fade_in ?? 0)
})
/** Words come and go by their motion; a fade they were given is still theirs to change. */
const fades = stillShown(() => it.value?.id, () => targets.value.some(i => i.kind === 'text' && (i.ov?.fade != null || !!(i.base as { fade?: number | null } | null | undefined)?.fade)))

/** One property of the selected item; quick repeats are one step of undo. */
function setKey<K extends OverrideKey>(key: K, value: Override[K]) {
  editAll((e, i) => setOverride(e, i.id, key, value), { group: key, fits: FITS[key] })
}

function setLength(want: number) {
  editAll((e, i) => {
    const ov = (i.ov || {}) as Record<string, unknown>
    // Several at once are cut to a length, never held past their end to reach it.
    const to = many.value ? Math.min(want, clipRoom(i)) : want
    let next = e
    for (const [key, value] of Object.entries(lengthEdit(i, to, fps.value))) {
      if (key === 'freeze' && !value && ov.freeze == null && !(i as VisualItem).freeze) continue
      next = setOverride(next, i.id, key as OverrideKey, value as any)
    }
    return next
  }, { group: 'length' })
}

function setTextLength(want: number) {
  const doc = state.timeline
  if (!doc) return
  editAll((e, i) => {
    const { edits } = planTextTrim(i, 'end', want - i.duration, doc.fps, doc.duration)
    return edits.out_delta === undefined ? e : setOverride(e, i.id, 'out_delta', edits.out_delta)
  }, { group: 'out_delta' })
}

function setSpeed(v: number) {
  editAll((e, i) => Object.entries(speedEdit(i as VisualItem, round2(v))).reduce(
    (next, [key, value]) => setOverride(next, i.id, key as OverrideKey, value as any), e), { group: 'speed', fits: FITS.speed })
}
function undoSpeed() {
  editAll((e, i) => {
    const { speed: _, ...trim } = speedEdit(i as VisualItem, 1)
    return undoOverride(Object.entries(trim).reduce((next, [key, value]) => setOverride(next, i.id, key as OverrideKey, value as any), e), i.id, ['speed'])
  }, { fits: FITS.speed })
}

function setFrame(change: Framing) {
  editAll((e, i) => setOverride(e, i.id, 'frame', { ...(editor.handNow(e, i.id, 'frame') || {}), ...change }),
    { group: `frame:${Object.keys(change).join()}`, fits: i => i.kind === 'clip' || i.kind === 'still' })
}

const move = computed(() => ({ kind: 'none' as Move['kind'], amount: MOVE_AMOUNT, ...((it.value as VisualItem | null)?.move || {}) }))
function setMove(change: Partial<Move>) {
  editAll((e, i) => {
    const now = (i as VisualItem).move
    const next: Move = { kind: 'none', ...now, ...(editor.handNow(e, i.id, 'move') || {}), ...change }
    return setOverride(e, i.id, 'move', next.kind === 'none' ? { kind: 'none' } : next)
  }, { group: 'amount' in change ? 'move' : undefined, fits: i => i.track === 'V1' && isPictureItem(i) })
}

const layer = computed(() => (isLayer(it.value) ? it.value : null))
function setPlace(where: typeof PLACES[number]['value']) {
  if (layer.value && state.timeline) setKey('place', where === 'full' ? { full: true } : cornerPlace(state.timeline, layer.value, where))
}
const isPictureItem = (i: TimelineItem): i is VisualItem => i.kind === 'clip' || i.kind === 'still'
const adjust = computed<Adjust>(() => (it.value as VisualItem | null)?.adjust || {})
const withAdjust = (e: Edits, i: TimelineItem, now: Adjust) =>
  setOverride(e, i.id, 'adjust', Object.fromEntries(Object.entries(now).filter(([, v]) => v)) as Adjust)
function setAdjust(key: keyof Adjust, value: number) {
  editAll((e, i) => withAdjust(e, i, { ...(editor.handNow(e, i.id, 'adjust') ?? (i as VisualItem).adjust), [key]: round2(value) }), { group: `adjust:${key}`, fits: isPictureItem })
}
const sameAdjust = (a?: Adjust | null, b?: Adjust | null) => ADJUSTMENTS.every(({ key }) => (a?.[key] || 0) === (b?.[key] || 0))
const colorsDiffer = computed(() => main.value.some(m => isPictureItem(m) && !sameAdjust(m.adjust, adjust.value)))
function colorAll() {
  const want = adjust.value
  editor.edit(e => main.value.filter(isPictureItem).filter(m => !sameAdjust(m.adjust, want)).reduce((next, m) => withAdjust(next, m, want), e))
}

function setTransition(kind: Transition['kind'], duration?: number) {
  const i = joined.value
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
  editAll((e, t) => setOverride(e, t.id, 'transition', tr), { group: duration != null ? 'transition-length' : undefined, fits: t => t.id !== main.value[0]?.id })
}

function setVolume(db: number) {
  const i = it.value
  if (!i) return
  setKey(i.kind === 'audio' ? 'gain_db' : 'volume_db', round2(db))
}

function setCardColor(color: string) {
  editAll((e, i) => setOverride(e, i.id, 'color', color.toUpperCase()), { group: 'color', fits: i => i.kind === 'card' })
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
  if (many.value) {
    editAll((e, t) => undoOverride(e, t.id, itemChanges(t).flatMap(c => c.keys).filter(k => keys.includes(k))))
    return
  }
  const all = [...keys]
  // With no trim left, the take they were made on goes too.
  if (keys.some(k => TRIMS.includes(k)) && ov.trim_take != null && !TRIMS.some(k => !keys.includes(k) && Number(ov[k]) !== 0 && ov[k] != null)) all.push('trim_take')
  editor.edit(e => undoOverride(e, i.id, all), { reveal: i.id })
}
/** Take the named properties back to what the video's program says. */
function undo(...names: string[]) {
  undoChange(changes.value.filter(c => names.includes(c.name)).flatMap(c => c.keys))
}
/** Whether a graphic's own box was pulled on the picture, or an arrow's ends. */
const pulledBox = computed(() => it.value?.kind === 'graphic' && !!it.value.ov?.element?.box)
const movedEnds = computed(() => it.value?.kind === 'graphic' && !!(it.value.ov?.element?.start || it.value.ov?.element?.end) && it.value.element.type === 'arrow')
/** `key` without some of what the hand set in it. */
function without(e: Edits, id: string, key: 'element' | 'style', names: string[]): Edits {
  const hand = (editor.handNow(e, id, key) || {}) as Record<string, unknown>
  if (!names.some(n => n in hand)) return e
  const rest = Object.fromEntries(Object.entries(hand).filter(([k]) => !names.includes(k)))
  return setOverride(e, id, key, Object.keys(rest).length ? rest as any : null)
}
const resetElement = (...names: string[]) => editAll((e, i) => without(e, i.id, 'element', names))
/** The size the program gave it: by its number, its box, and how wide its lines may be. */
function unsized(e: Edits, i: TimelineItem): Edits {
  const sized = editor.handNow(e, i.id, 'size') != null
  const hand = editor.handNow(e, i.id, 'element')
  let next = without(e, i.id, 'style', ['wrap'])
  if (hand) {
    const rest = withoutSize(hand, sized)
    if (JSON.stringify(rest) !== JSON.stringify(hand)) next = setOverride(next, i.id, 'element', Object.keys(rest).length ? rest : null)
  }
  // Straight to the program's, past what a version was saved with.
  return sized ? setOverride(next, i.id, 'size', null) : next
}
const resetSize = () => editAll(unsized)

const isNewPlace = (p: Override['place']) => !!p && 'w' in p && p.x === NEW_PLACE.x && p.y === NEW_PLACE.y && p.w === NEW_PLACE.w
/** Of several picked together, those moved or sized by hand. */
const placedByHand = computed(() => editor.selectedItems.value.filter(i => {
  const ov = i.ov
  return !!ov && (ov.size != null || ov.position != null || (isLayer(i) && ov.place != null && !(i.added && isNewPlace(ov.place))) || (i.kind === 'graphic' && (!!ov.element?.box || (i.element.type === 'arrow' && !!(ov.element?.start || ov.element?.end)))))
}))
/** All of them back to the sizes and places the program gave them, in one step. */
function resetPlaces() {
  const all = placedByHand.value
  editor.edit(e => all.reduce((next, i) => {
    // One put in by hand goes back to where it was put.
    if (isLayer(i)) return setOverride(next, i.id, 'place', i.added ? NEW_PLACE : null)
    const back = unsized(next, i)
    const rest = i.kind === 'graphic' && i.element.type === 'arrow' ? without(back, i.id, 'element', ['start', 'end']) : back
    return editor.handNow(rest, i.id, 'position') == null ? rest : setOverride(rest, i.id, 'position', null)
  }, e))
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
