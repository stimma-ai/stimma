<template>
  <div v-if="specs.length" data-testid="scalable-controls">
    <div class="flex h-6 items-center gap-2 coarse:h-11">
      <h4 class="m-0 text-xs font-semibold text-content-secondary">Controls</h4>
      <Spinner v-if="rendering" size="sm" />
      <div class="flex-1"></div>
      <template v-if="canUndo || canRedo">
        <Tooltip text="Undo">
          <IconButton aria-label="Undo" :disabled="!canUndo || saving" data-testid="controls-undo" @click="undo"><ArrowUturnLeftIcon class="h-3.5 w-3.5" /></IconButton>
        </Tooltip>
        <Tooltip text="Redo">
          <IconButton aria-label="Redo" :disabled="!canRedo || saving" data-testid="controls-redo" @click="redo"><ArrowUturnRightIcon class="h-3.5 w-3.5" /></IconButton>
        </Tooltip>
      </template>
      <button
        v-if="dirty"
        type="button"
        :disabled="saving"
        class="rounded-md px-1.5 py-0.5 text-[11px] text-content-tertiary hover:bg-overlay-subtle hover:text-content coarse:min-h-11 coarse:px-3"
        data-testid="controls-reset"
        @click="reset()"
      >Reset</button>
      <slot name="header-end" />
    </div>

    <!-- The palette browser takes the place of the list while it is open.
         Both hold still while a save is on its way. -->
    <ControlPaletteBrowser
      v-if="browsing && colorSpecs.length > 1"
      :inert="saving || undefined"
      class="mt-1.5"
      :specs="colorSpecs"
      :values="values"
      :saved="saved"
      :seed="item?.asset_id ?? item?.id ?? 1"
      @apply="(changes, palette) => setMany(changes, { palette })"
      @rearrange="rearrange"
      @close="browsing = false"
    />
    <div v-else class="mt-1.5" :class="columns > 1 ? 'columns-2 gap-x-8' : ''" :inert="saving || undefined" data-testid="controls-list">
      <div v-for="group in groups" :key="group.key" class="break-inside-avoid">
        <!-- Colors move together first: the palette, then each one. -->
        <div v-if="group.palette" class="group/control py-1.5" data-control="palette">
          <div class="flex h-6 items-center gap-1.5">
            <span class="text-[13px]" :class="group.specs.some(isChanged) ? 'text-content' : 'text-content-secondary'">Colors</span>
            <div class="flex-1"></div>
            <ControlReset v-if="group.specs.some(isChanged)" @click="reset(group.specs.map(spec => spec.name))" />
          </div>
          <div class="mt-0.5">
            <ControlPalette
              :specs="group.specs"
              :values="values"
              :palettes="palettes"
              :applied="applied"
              :changed="group.specs.some(isChanged)"
              @apply="setMany"
              @browse="browsing = true"
            />
          </div>
        </div>
        <div
          v-for="spec in group.specs"
          :key="spec.name"
          class="group/control py-1.5"
          :data-control="spec.name"
        >
          <!-- Stacked: words and pictures get the full width. -->
          <template v-if="spec.kind === 'text' || spec.kind === 'media'">
            <div class="flex h-6 items-center gap-1.5">
              <span class="text-[13px]" :class="isChanged(spec) ? 'text-content' : 'text-content-secondary'">{{ spec.label }}</span>
              <Tag v-if="spec.added">New</Tag>
              <div class="flex-1"></div>
              <ControlReset v-if="isChanged(spec)" @click="reset(spec.name)" />
            </div>
            <textarea
              v-if="spec.kind === 'text' && spec.multiline"
              :ref="el => trackText(spec.name, el)"
              :value="values[spec.name]"
              rows="1"
              :aria-label="spec.label"
              class="mt-0.5 block max-h-48 w-full min-w-0 resize-none overflow-y-auto rounded-md border border-transparent bg-overlay-subtle px-2.5 py-1.5 text-[13px] leading-snug text-content focus:border-accent focus:outline-none focus-visible:ring-2 ring-accent/40 custom-scrollbar coarse:min-h-11"
              spellcheck="false"
              @input="set(spec.name, $event.target.value); fitText($event.target)"
              @keydown.stop
            ></textarea>
            <input
              v-else-if="spec.kind === 'text'"
              :value="values[spec.name]"
              type="text"
              :aria-label="spec.label"
              class="mt-0.5 block w-full min-w-0 rounded-md border border-transparent bg-overlay-subtle px-2.5 py-1.5 text-[13px] text-content focus:border-accent focus:outline-none focus-visible:ring-2 ring-accent/40 coarse:min-h-11"
              spellcheck="false"
              @input="set(spec.name, $event.target.value)"
              @keydown.stop
            />
            <div v-else class="mt-0.5 flex items-center gap-2.5">
              <button
                :ref="el => { if (el) mediaAnchors[spec.name] = el }"
                type="button"
                class="h-14 w-14 flex-shrink-0 overflow-hidden rounded-media bg-matte ring-accent/60 focus-visible:outline-none focus-visible:ring-2"
                :aria-label="`Replace ${spec.label.toLowerCase()}`"
                @click="pickerFor = spec.name"
              >
                <MediaImage
                  v-if="values[spec.name]?.media_id"
                  :media-id="values[spec.name].media_id"
                  :thumbnail="true"
                  :thumbnail-size="128"
                  :enable-context-menu="false"
                  :draggable="false"
                  container-class="h-full w-full"
                />
              </button>
              <button
                type="button"
                class="-ml-1.5 rounded-md px-1.5 py-1 text-xs text-content-secondary hover:bg-overlay-subtle hover:text-content coarse:min-h-11 coarse:px-3"
                @click="pickerFor = spec.name"
              >Replace</button>
            </div>
          </template>

          <!-- Value rows: label, the control, the value. -->
          <div v-else class="flex min-h-7 items-center gap-2.5">
            <span class="flex w-[5.5rem] flex-shrink-0 items-center gap-1.5">
              <span
                class="truncate text-[13px]"
                :class="isChanged(spec) ? 'text-content' : 'text-content-secondary'"
                :title="spec.description || undefined"
              >{{ spec.label }}</span>
              <Tag v-if="spec.added">New</Tag>
            </span>

            <template v-if="spec.kind === 'number' && spec.min != null && spec.max != null">
              <input
                type="range"
                :value="values[spec.name]"
                :min="spec.min" :max="spec.max" :step="spec.step"
                :aria-label="spec.label"
                class="h-1 min-w-0 flex-1 cursor-pointer appearance-none rounded-full bg-overlay-light coarse:h-11 coarse:bg-clip-content coarse:py-5 [&::-webkit-slider-thumb]:h-3.5 [&::-webkit-slider-thumb]:w-3.5 [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full [&::-webkit-slider-thumb]:bg-content coarse:[&::-webkit-slider-thumb]:h-5 coarse:[&::-webkit-slider-thumb]:w-5 [&::-moz-range-thumb]:h-3.5 [&::-moz-range-thumb]:w-3.5 [&::-moz-range-thumb]:appearance-none [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-0 [&::-moz-range-thumb]:bg-content"
                :style="rangeFill(spec)"
                @input="set(spec.name, Number($event.target.value))"
              />
              <span class="w-9 flex-shrink-0 text-right coarse:w-auto">
                <ScrubValue
                  :model-value="Number(values[spec.name])"
                  :min="spec.min" :max="spec.max" :step="spec.step"
                  :non-default="isChanged(spec)"
                  :label="spec.label"
                  :default-value="Number(saved[spec.name])"
                  @update:model-value="set(spec.name, $event)"
                />
              </span>
            </template>

            <template v-else-if="spec.kind === 'number'">
              <div class="flex-1"></div>
              <input
                :value="values[spec.name]"
                type="number"
                :aria-label="spec.label"
                class="w-20 border-b border-transparent bg-transparent text-right font-mono text-xs tabular-nums text-content-secondary outline-none [appearance:textfield] focus:border-accent focus:text-content coarse:min-h-11 [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
                @change="set(spec.name, Number($event.target.value))"
                @keydown.stop
              />
            </template>

            <template v-else-if="spec.kind === 'seed'">
              <div class="flex-1"></div>
              <input
                :value="values[spec.name]"
                type="number"
                :aria-label="spec.label"
                class="w-20 border-b border-transparent bg-transparent text-right font-mono text-xs tabular-nums outline-none [appearance:textfield] focus:border-accent focus:text-content coarse:min-h-11 [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
                :class="isChanged(spec) ? 'text-accent-hi' : 'text-content-secondary'"
                @change="set(spec.name, Math.max(0, Math.round(Number($event.target.value))))"
                @keydown.stop
              />
              <Tooltip text="Roll a new seed">
                <button
                  type="button"
                  aria-label="Roll a new seed"
                  class="-mr-1 flex h-6 w-6 items-center justify-center rounded-md text-content-tertiary transition-colors hover:bg-overlay-subtle hover:text-content coarse:h-11 coarse:w-11"
                  @click="set(spec.name, Math.floor(Math.random() * 100000))"
                >
                  <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor" class="h-4 w-4">
                    <rect x="3.5" y="3.5" width="17" height="17" rx="3.5" />
                    <circle cx="8.5" cy="8.5" r="1.15" fill="currentColor" stroke="none" />
                    <circle cx="15.5" cy="8.5" r="1.15" fill="currentColor" stroke="none" />
                    <circle cx="12" cy="12" r="1.15" fill="currentColor" stroke="none" />
                    <circle cx="8.5" cy="15.5" r="1.15" fill="currentColor" stroke="none" />
                    <circle cx="15.5" cy="15.5" r="1.15" fill="currentColor" stroke="none" />
                  </svg>
                </button>
              </Tooltip>
            </template>

            <template v-else-if="spec.kind === 'color'">
              <div class="flex-1"></div>
              <ControlColor
                :model-value="String(values[spec.name] ?? '')"
                :label="spec.label"
                :changed="isChanged(spec)"
                @update:model-value="set(spec.name, $event)"
              />
            </template>

            <template v-else-if="spec.kind === 'enum'">
              <div class="flex-1"></div>
              <SettingsDropdown
                class="coarse:[&>button]:min-h-11"
                :model-value="String(values[spec.name] ?? '')"
                :options="spec.options.map(option => ({ value: String(option), label: optionLabel(option) }))"
                :marked="isChanged(spec)"
                quiet
                @update:model-value="set(spec.name, $event)"
              />
            </template>

            <template v-else-if="spec.kind === 'boolean'">
              <div class="flex-1"></div>
              <Toggle :model-value="!!values[spec.name]" :label="spec.label" @update:model-value="set(spec.name, $event)" />
            </template>

            <ControlReset v-if="isChanged(spec) && spec.kind !== 'number'" class="-mr-1" @click="reset(spec.name)" />
          </div>
        </div>
      </div>
    </div>

    <div v-if="error" class="mt-1.5 text-xs text-red-400" role="alert">{{ error }}</div>

    <!-- Unsaved changes: keep them as a version, or let them go. -->
    <div v-if="dirty" class="mt-2.5 flex items-center gap-1.5" :class="pinSave ? 'sticky -bottom-3 z-10 -mx-3 -mb-3 border-t border-edge-subtle bg-surface px-3 py-2' : ''">
      <div class="flex items-stretch">
        <Button size="sm" :class="edited ? '' : '!rounded-r-none'" :loading="saving" data-testid="controls-save" @click="save()">Save version</Button>
        <button
          v-if="!edited"
          ref="saveMenuButton"
          type="button"
          aria-label="More save options"
          class="flex items-center rounded-r-md border-l border-accent-on/20 bg-accent px-1 text-accent-on transition-colors hover:bg-accent-hi focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:min-w-11 coarse:justify-center"
          @click.stop="openSaveMenu"
        >
          <ChevronDownIcon class="h-3.5 w-3.5" />
        </button>
      </div>
      <div class="flex-1"></div>
      <button
        type="button"
        class="flex h-7 select-none items-center rounded-md px-2 text-xs font-medium transition-colors coarse:h-11 coarse:px-3"
        :class="comparing ? 'bg-overlay-medium text-content' : 'text-content-secondary hover:bg-overlay-subtle hover:text-content'"
        :aria-pressed="comparing"
        data-testid="controls-compare"
        @click="compare()"
      >Compare</button>
      <ActionMenu
        v-if="saveMenu"
        :x="saveMenu.x"
        :y="saveMenu.y"
        :actions="saveActions"
        @close="saveMenu = null"
      />
    </div>

    <MediaPickerPopover
      v-if="pickerFor"
      accept="image"
      :anchor-el="mediaAnchors[pickerFor]"
      :allow-video-frames="false"
      :show-drop-hint="false"
      :intent-label="`Replaces ${specs.find(spec => spec.name === pickerFor)?.label.toLowerCase()}`"
      @pick="pickMedia"
      @close="pickerFor = null"
    />
  </div>
</template>

<script setup>
// The controls form. Built from the kit's own controls rather than
// FlowInputForm: controls are live (no Apply), need color, and sit in a
// 320px panel.
import { computed, h, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ArrowUturnLeftIcon, ArrowUturnRightIcon, ChevronDownIcon } from '@heroicons/vue/24/outline'
import { addToast } from '../../composables/useToasts'
import { useScalableControls } from '../../composables/useScalableControls'
import { MediaImage } from '../media'
import ActionMenu from '../ActionMenu.vue'
import MediaPickerPopover from '../generation/MediaPickerPopover.vue'
import Button from '../ui/Button.vue'
import IconButton from '../ui/IconButton.vue'
import ScrubValue from '../ui/ScrubValue.vue'
import SettingsDropdown from '../ui/SettingsDropdown.vue'
import Spinner from '../ui/Spinner.vue'
import Tag from '../ui/Tag.vue'
import Toggle from '../ui/Toggle.vue'
import Tooltip from '../ui/Tooltip.vue'
import ControlColor from './ControlColor.vue'
import ControlPalette from './ControlPalette.vue'
import ControlPaletteBrowser from './ControlPaletteBrowser.vue'
import { nextArrangement } from './palettes'

const props = defineProps({
  item: { type: Object, default: null },
  // Keep the save row in view while the controls scroll (a panel of their own).
  pinSave: { type: Boolean, default: false },
  // Two columns of controls, for a wide deck under the picture.
  columns: { type: Number, default: 1 },
  // A save from a chat's preview panel shows in that chat.
  chatId: { type: [Number, String], default: null },
  // Controls that apply as they change (the image editor's base) instead of a draft to save.
  controls: { type: Object, default: null },
})
const emit = defineEmits(['saved'])

const ControlReset = (_, { attrs }) => h(Tooltip, { text: 'Back to the saved value' }, () => h('button', {
  ...attrs,
  type: 'button',
  'aria-label': 'Back to the saved value',
  class: ['flex h-6 w-6 flex-shrink-0 items-center justify-center rounded-md text-content-tertiary opacity-0 transition-opacity hover:bg-overlay-subtle hover:text-content group-hover/control:opacity-100 focus-visible:opacity-100 [[data-pointer=coarse]_&]:opacity-100 coarse:h-11 coarse:w-11', attrs.class],
}, h(ArrowUturnLeftIcon, { class: 'h-3.5 w-3.5' })))
ControlReset.inheritAttrs = false

const {
  specs, saved, values, palettes, applied, changedNames, dirty, rendering, comparing, saving, error, note,
  set, setMany, reset, compare, save: commit, undo, redo, canUndo, canRedo,
  edited,
} = props.controls ?? useScalableControls(() => props.item)

// Colors are gathered where the first one sits, under a palette, once an
// image has two or more. Every other control keeps the program's order.
const groups = computed(() => {
  const colors = specs.value.filter(spec => spec.kind === 'color')
  if (colors.length < 2) return specs.value.map(spec => ({ key: spec.name, specs: [spec], palette: false }))
  const out = []
  for (const spec of specs.value) {
    if (spec.kind !== 'color') out.push({ key: spec.name, specs: [spec], palette: false })
    else if (spec === colors[0]) out.push({ key: 'colors', specs: colors, palette: true })
  }
  return out
})

// Keys. Undo and redo step the draft, outside a text field. Escape leaves the
// palette browser before it reaches the host.
function onKey(event) {
  if (event.key === 'Escape' && browsing.value) {
    event.preventDefault()
    event.stopPropagation()
    browsing.value = false
    return
  }
  if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'z') return
  const el = event.target
  if (el?.isContentEditable || (['INPUT', 'TEXTAREA', 'SELECT'].includes(el?.tagName) && el.type !== 'range')) return
  if (!canUndo.value && !canRedo.value) return
  event.preventDefault()
  event.stopPropagation()
  if (event.shiftKey) redo()
  else undo()
}
onMounted(() => window.addEventListener('keydown', onKey, true))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey, true))

// Multi-line text fits its words, wrapped lines included, up to a tall box
// that then scrolls. It refits when the words change (typing, undo, reset)
// and when the panel's width rewraps them.
const textAreas = new Map()
const textWidths = new WeakMap()
const textObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(entries => {
  for (const entry of entries) {
    const width = entry.contentRect.width
    if (textWidths.get(entry.target) === width) continue
    textWidths.set(entry.target, width)
    fitText(entry.target)
  }
})
function fitText(el) {
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${el.scrollHeight + el.offsetHeight - el.clientHeight}px`
}
function trackText(name, el) {
  const previous = textAreas.get(name)
  if (previous === el) return
  if (previous) textObserver?.unobserve(previous)
  if (!el) {
    textAreas.delete(name)
    return
  }
  textAreas.set(name, el)
  textObserver?.observe(el)
  fitText(el)
}
watch(values, () => nextTick(() => textAreas.forEach(fitText)), { deep: true })
onBeforeUnmount(() => textObserver?.disconnect())

// Browsing palettes: the same colors can also trade places.
const browsing = ref(false)
const colorSpecs = computed(() => specs.value.filter(spec => spec.kind === 'color'))
watch(() => props.item?.asset_id ?? props.item?.id, () => { browsing.value = false })
function rearrange() {
  setMany(nextArrangement(colorSpecs.value, values.value), { palette: applied.value })
}

const isChanged = spec => changedNames.value.includes(spec.name)
const optionLabel = option => String(option).replace(/_/g, ' ').replace(/^./, c => c.toUpperCase())

function rangeFill(spec) {
  const pct = ((Number(values.value[spec.name]) - spec.min) / (spec.max - spec.min)) * 100
  const color = isChanged(spec) ? 'rgb(var(--color-accent-hi-rgb))' : 'rgb(var(--color-text-tertiary-rgb))'
  // An image, not the `background` shorthand, which would undo the touch
  // track's content-box clip and paint the whole 44px target.
  return { backgroundImage: `linear-gradient(to right, ${color} ${pct}%, var(--color-overlay-light) ${pct}%)` }
}

// --- pictures ---------------------------------------------------------------
const mediaAnchors = reactive({})
const pickerFor = ref(null)
function pickMedia(mediaId) {
  set(pickerFor.value, { media_id: mediaId })
  pickerFor.value = null
}

// --- saving -----------------------------------------------------------------
const saveMenuButton = ref(null)
const saveMenu = ref(null)
function openSaveMenu() {
  const rect = saveMenuButton.value.getBoundingClientRect()
  saveMenu.value = { x: rect.left - 80, y: rect.bottom + 4 }
}
const saveActions = computed(() => [
  { id: 'version', label: 'Save a new version of this asset', action: () => save() },
  { id: 'asset', label: 'Save as new asset', action: () => save({ asNew: true }) },
])
async function save(options = {}) {
  try {
    const result = await commit({ ...options, chatId: props.chatId })
    if (!result) return
    addToast(options.asNew ? 'Saved as a new asset' : `Saved version ${result.revision_number}`, 'success')
    emit('saved', result)
  } catch (error) {
    addToast(error?.response?.data?.detail || 'Could not save', 'error')
  }
}

defineExpose({ dirty, note, changedNames })
</script>
