<template>
  <div data-testid="control-palette-browser">
    <div class="flex h-7 items-center gap-1">
      <button
        type="button"
        class="-ml-1.5 flex h-7 items-center gap-1 rounded-md pl-1 pr-2 coarse:h-11 text-[13px] text-content hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
        data-testid="control-palette-back"
        @click="$emit('close')"
      >
        <ChevronLeftIcon class="h-3.5 w-3.5 text-content-tertiary" />
        Colors
      </button>
      <div class="flex-1"></div>
      <!-- What is on the image now, in the program's order. -->
      <span class="flex h-5 w-20 flex-shrink-0 overflow-hidden rounded">
        <span v-for="spec in specs" :key="spec.name" class="h-full flex-1" :style="{ background: values[spec.name] }"></span>
      </span>
      <Tooltip text="Swap colors">
        <IconButton aria-label="Swap colors" data-testid="control-palette-swap" @click="$emit('rearrange')">
          <ArrowsRightLeftIcon class="h-4 w-4" />
        </IconButton>
      </Tooltip>
    </div>

    <SegmentedControl v-if="tabs.length > 1" v-model="tab" :options="tabs" aria-label="Where palettes come from" block class="mt-2" />

    <!-- Library: a big set, in an order that is this image's own. -->
    <template v-if="tab === 'library'">
      <div class="mt-2.5 flex h-6 flex-wrap items-center gap-1.5 coarse:h-auto coarse:gap-3" role="radiogroup" aria-label="Has this color">
        <button
          v-for="family in HUE_FAMILIES"
          :key="family.key"
          type="button"
          role="radio"
          :aria-checked="hue === family.key"
          :aria-label="family.label"
          class="h-4 w-4 flex-shrink-0 rounded-full ring-offset-2 ring-offset-surface transition-shadow focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 coarse:h-7 coarse:w-7"
          :class="hue === family.key ? 'ring-2 ring-selection' : 'hover:ring-2 hover:ring-edge'"
          :style="{ background: family.swatch }"
          :data-hue="family.key"
          @click="hue = hue === family.key ? null : family.key"
        ></button>
        <div class="flex-1"></div>
        <span class="text-[11px] tabular-nums text-content-tertiary">{{ ordered.length }}</span>
      </div>
      <div v-if="loading" class="flex h-24 items-center justify-center"><Spinner size="sm" /></div>
      <template v-else>
        <div ref="grid" class="mt-2 grid grid-cols-[repeat(auto-fill,minmax(7rem,1fr))] gap-2" @keydown="onGridKey">
          <button
            v-for="palette in ordered.slice(0, shown)"
            :key="palette.id"
            type="button"
            class="flex h-7 overflow-hidden rounded coarse:h-11 ring-offset-2 ring-offset-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="isCurrent(palette) ? 'ring-2 ring-selection' : ''"
            :aria-pressed="isCurrent(palette)"
            :aria-label="palette.name"
            :title="palette.color_names?.join(' · ')"
            data-palette
            @click="pick(palette)"
          >
            <span v-for="(color, index) in laidOut(palette)" :key="index" class="h-full flex-1" :style="{ background: color }"></span>
          </button>
        </div>
        <button
          v-if="shown < ordered.length"
          type="button"
          class="mt-2 flex h-7 w-full items-center justify-center rounded-md coarse:h-11 text-xs text-content-secondary hover:bg-overlay-subtle hover:text-content"
          data-testid="control-palette-more"
          @click="shown += PAGE"
        >More</button>
      </template>
    </template>

    <!-- Yours: colors kept from any image. -->
    <template v-else-if="tab === 'yours'">
      <div class="mt-2.5 grid grid-cols-[repeat(auto-fill,minmax(7rem,1fr))] gap-2">
        <div v-for="palette in mine" :key="palette.id" class="group/mine relative">
          <button
            type="button"
            class="flex h-7 w-full overflow-hidden rounded coarse:h-11 ring-offset-2 ring-offset-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            :class="isCurrent(palette) ? 'ring-2 ring-selection' : ''"
            :aria-pressed="isCurrent(palette)"
            aria-label="Saved colors"
            data-palette
            @click="pick(palette)"
          >
            <span v-for="(color, index) in laidOut(palette)" :key="index" class="h-full flex-1" :style="{ background: color }"></span>
          </button>
          <button
            type="button"
            aria-label="Remove"
            class="absolute -right-1.5 -top-1.5 flex h-5 w-5 items-center justify-center rounded-full bg-surface text-content-tertiary opacity-0 shadow hover:text-content focus-visible:opacity-100 group-hover/mine:opacity-100 [[data-pointer=coarse]_&]:opacity-100 coarse:-right-2 coarse:-top-2 coarse:h-8 coarse:w-8"
            @click="removeMine(palette)"
          >
            <TrashIcon class="h-3 w-3" />
          </button>
        </div>
      </div>
      <button
        type="button"
        class="mt-2 flex h-7 items-center gap-1.5 rounded-md px-1.5 -ml-1.5 coarse:h-11 text-xs text-content-secondary hover:bg-overlay-subtle hover:text-content disabled:opacity-50"
        :disabled="keptAlready"
        data-testid="control-palette-keep"
        @click="keepColors"
      >
        <PlusIcon class="h-3.5 w-3.5" />
        Keep these colors
      </button>
    </template>

    <!-- Picture: the colors of anything in the library. -->
    <template v-else>
      <div class="mt-2.5 flex items-center gap-2.5">
        <button
          ref="pictureAnchor"
          type="button"
          class="flex h-14 w-14 flex-shrink-0 items-center justify-center overflow-hidden rounded-media bg-matte ring-accent/60 focus-visible:outline-none focus-visible:ring-2"
          aria-label="Choose a picture"
          data-testid="control-palette-picture"
          @click="picking = true"
        >
          <MediaImage
            v-if="pictureId"
            :media-id="pictureId"
            :thumbnail="true"
            :thumbnail-size="128"
            :enable-context-menu="false"
            :draggable="false"
            container-class="h-full w-full"
          />
          <PhotoIcon v-else class="h-5 w-5 text-content-tertiary" />
        </button>
        <button
          type="button"
          class="-ml-1.5 rounded-md px-1.5 py-1 text-xs text-content-secondary hover:bg-overlay-subtle hover:text-content coarse:min-h-11 coarse:px-3"
          @click="picking = true"
        >{{ pictureId ? 'Replace' : 'Choose a picture' }}</button>
        <Spinner v-if="reading" size="sm" />
      </div>
      <div v-if="fromPicture.length" class="mt-2.5 grid grid-cols-[repeat(auto-fill,minmax(7rem,1fr))] gap-2">
        <button
          v-for="(palette, index) in fromPicture"
          :key="index"
          type="button"
          class="flex h-7 overflow-hidden rounded coarse:h-11 ring-offset-2 ring-offset-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          :class="isCurrent(palette) ? 'ring-2 ring-selection' : ''"
          :aria-pressed="isCurrent(palette)"
          aria-label="Colors from the picture"
          data-palette
          @click="pick(palette)"
        >
          <span v-for="(color, at) in laidOut(palette)" :key="at" class="h-full flex-1" :style="{ background: color }"></span>
        </button>
      </div>
      <MediaPickerPopover
        v-if="picking"
        accept="image"
        :anchor-el="pictureAnchor"
        :allow-video-frames="false"
        :show-drop-hint="false"
        intent-label="Use its colors"
        @pick="readPicture"
        @close="picking = false"
      />
    </template>
  </div>
</template>

<script setup>
// The palette browser, behind the palette menu. Swatches only: nothing here
// renders the image, and a pick changes the one real picture. Three sources:
// the library (a large set from stimpacks), colors the person kept, and the
// colors of any picture.
import { computed, ref, watch } from 'vue'
import { ArrowsRightLeftIcon, ChevronLeftIcon, PhotoIcon, PlusIcon, TrashIcon } from '@heroicons/vue/24/outline'
import { addToast } from '../../composables/useToasts'
import { useMediaApi } from '../../composables/useMediaApi'
import { keepPalette, libraryPalettes, readKeptPalettes, removeKeptPalette } from '../../composables/useScalableControls'
import { MediaImage } from '../media'
import MediaPickerPopover from '../generation/MediaPickerPopover.vue'
import IconButton from '../ui/IconButton.vue'
import SegmentedControl from '../ui/SegmentedControl.vue'
import Spinner from '../ui/Spinner.vue'
import Tooltip from '../ui/Tooltip.vue'
import { HUE_FAMILIES, assignPalette, colorsOfPicture, combinations, hueFamily, orderForImage, paletteColors } from './palettes'

const props = defineProps({
  // The color controls, in the program's order.
  specs: { type: Array, required: true },
  values: { type: Object, required: true },
  saved: { type: Object, required: true },
  // Sets the browsing order, so each image opens on its own first screen.
  seed: { type: [Number, String], default: 1 },
})
const emit = defineEmits(['apply', 'rearrange', 'close'])

const PAGE = 24
const tab = ref('library')
const hue = ref(null)
const shown = ref(PAGE)
const loading = ref(true)
const library = ref([])
const mine = ref([])
const grid = ref(null)

const count = computed(() => props.specs.length)
const lower = hex => String(hex).toLowerCase()
const nowKey = computed(() => props.specs.map(spec => lower(props.values[spec.name])).sort().join())
const isCurrent = palette => paletteColors(palette).map(lower).sort().join() === nowKey.value
const laidOut = (palette) => {
  const colors = assignPalette(palette, props.specs, props.saved)
  return props.specs.map(spec => colors[spec.name])
}

// The library tab is there only when a stimpack provides palettes.
const tabs = computed(() => [
  ...(library.value.length ? [{ value: 'library', label: 'Library' }] : []),
  { value: 'yours', label: 'Yours' },
  { value: 'picture', label: 'Picture' },
])
const ofCount = list => list.filter(row => row.colors.length === count.value)

async function load() {
  loading.value = true
  mine.value = ofCount(readKeptPalettes())
  try {
    library.value = await libraryPalettes(count.value)
  } catch {
    library.value = []
  } finally {
    loading.value = false
    if (!library.value.length && tab.value === 'library') tab.value = 'yours'
  }
}
watch(count, load, { immediate: true })

const ordered = computed(() => {
  const rows = hue.value ? library.value.filter(palette => palette.colors.some(color => hueFamily(color) === hue.value)) : library.value
  return orderForImage(rows, props.specs, props.saved, props.seed)
})
watch(hue, () => { shown.value = PAGE })

function pick(palette) {
  emit('apply', assignPalette(palette, props.specs, props.saved), palette.name ? { name: palette.name, colors: [...palette.colors] } : null)
}

// Arrow keys walk the grid and put each palette on the image as they go.
function onGridKey(event) {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key]
  if (!step) return
  const buttons = [...grid.value.querySelectorAll('[data-palette]')]
  const at = buttons.indexOf(document.activeElement)
  const next = buttons[at + step]
  if (at < 0 || !next) return
  event.preventDefault()
  event.stopPropagation()
  next.focus()
  next.click()
}

// --- yours --------------------------------------------------------------------
const keptAlready = computed(() => mine.value.some(isCurrent))
function keepColors() {
  try {
    mine.value = ofCount(keepPalette(props.specs.map(spec => props.values[spec.name])))
  } catch {
    addToast('Could not keep these colors', 'error')
  }
}
function removeMine(palette) {
  try {
    mine.value = ofCount(removeKeptPalette(palette.id))
  } catch {
    addToast('Could not remove it', 'error')
  }
}

// --- picture ------------------------------------------------------------------
const { getThumbnailUrl } = useMediaApi()
const pictureAnchor = ref(null)
const picking = ref(false)
const pictureId = ref(null)
const reading = ref(false)
const pictureColors = ref([])
const fromPicture = computed(() => orderForImage(combinations(pictureColors.value, count.value), props.specs, props.saved, props.seed).slice(0, 12))
async function readPicture(mediaId) {
  picking.value = false
  pictureId.value = mediaId
  reading.value = true
  try {
    pictureColors.value = await colorsOfPicture(getThumbnailUrl(mediaId, 256, { mode: 'fit' }), Math.max(6, count.value + 2))
    if (fromPicture.value.length) pick(fromPicture.value[0])
  } catch {
    addToast('Could not read that picture', 'error')
  } finally {
    reading.value = false
  }
}
</script>
