<template>
  <!-- Each attached element's images, at the top of Reference images.
       Hierarchy: the section header (MediaPicker's) > a label line per element > (opened,
       past 12 images) the filter > one grid: images in use first, then the rest.
       Every tile is square on a 4-column grid at every size, so 1-4 images are exactly
       one row. A hairline ends the elements' part; the user's own images follow.
       An element with no images (a style) shows nothing here. -->
  <div v-if="groups.length" class="space-y-4 pb-4 mb-4 border-b border-edge-subtle" data-element-ref-browser>
    <section v-for="g in groups" :key="g.asset_id" data-element-ref-group :data-element-asset-id="g.asset_id">
      <!-- Label line. The row opens and closes (the caret is its button); Reset forgets
           the user's checks for this element. -->
      <div
        class="flex w-full min-h-8 coarse:min-h-11 items-center gap-1.5"
        :class="g.browsable ? 'cursor-pointer' : ''"
        data-element-ref-label
        @click="g.browsable && toggleOpen(g)"
      >
        <span class="min-w-0 truncate text-xs font-medium text-content-secondary">{{ g.name }}</span>
        <span class="flex-none text-xs tabular-nums text-content-tertiary" data-element-ref-count>{{ g.inUse }} of {{ g.tiles.length }}</span>
        <Spinner v-if="working && g.tiles.length >= 2" size="sm" class="flex-none !w-3 !h-3" />
        <span class="flex-1" />
        <button
          v-if="g.overridden"
          type="button"
          class="flex-none text-xs text-content-tertiary hover:text-content rounded-md px-1 -mx-1 coarse:min-h-11 focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
          data-element-ref-reset
          @click.stop="elements?.resetChoices(g.asset_id)"
        >Reset</button>
        <button
          v-if="g.browsable"
          type="button"
          class="flex-none flex items-center justify-center w-6 h-6 -mr-1 coarse:w-11 coarse:h-11 coarse:-mr-3 rounded-md text-content-muted hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
          :aria-expanded="g.open"
          :aria-label="g.open ? `Show fewer ${g.name} images` : `Show all ${g.name} images`"
          data-element-ref-caret
          @click.stop="toggleOpen(g)"
        >
          <Caret :open="g.open" />
        </button>
      </div>

      <template v-if="g.open && g.filterable">
        <SearchField
          class="mt-1"
          clearable
          :model-value="filters[g.asset_id] || ''"
          :placeholder="`Filter ${g.name}`"
          data-element-ref-filter
          @update:model-value="filters[g.asset_id] = $event"
          @escape="filters[g.asset_id] = ''"
        />
        <p v-if="g.query" class="mt-1.5 text-xs text-content-tertiary" data-element-ref-matches>{{ g.rest.length === 1 ? '1 match' : `${g.rest.length} matches` }}</p>
      </template>

      <!-- One grid: in use first, then the rest. A large element on desktop or the Fold
           scrolls in a window of whole rows (fading at the bottom while there's more); on
           a phone, two rows and "Show all". -->
      <div
        v-if="g.shown.length"
        :ref="el => observe(g.asset_id, el as HTMLElement | null)"
        :class="[GRID, g.open && g.filterable ? 'mt-2' : 'mt-1', g.windowed ? 'overflow-y-auto overscroll-contain snap-y snap-mandatory [scrollbar-width:thin]' : '']"
        :style="g.windowed ? windowStyle(g.asset_id) : undefined"
        data-element-ref-grid
        @scroll="g.windowed && onScroll(g.asset_id, $event)"
      >
        <ElementTile
          v-for="t in g.shown"
          :key="t.member_key"
          :member-key="t.member_key"
          :media-id="t.media_id"
          :title="t.title"
          :caption="t.caption"
          :checked="t.checked"
          :picked-by="elements?.pickedBy(g.asset_id, t.member_key)"
          :class="g.windowed ? 'snap-start' : ''"
          @toggle="elements?.toggleImage(g.asset_id, t.member_key)"
          @view="$emit('view-media', t.media_id)"
        />
      </div>
      <p v-else-if="g.open && g.query" class="mt-2 text-xs text-content-tertiary">No matches</p>
      <button
        v-if="g.clipped"
        type="button"
        class="mt-2 text-xs font-medium text-content-secondary hover:text-content coarse:min-h-11"
        data-element-ref-show-all
        @click="showAll[g.asset_id] = true"
      >Show all {{ g.restTotal }}</button>

      <Transition enter-from-class="opacity-0" leave-to-class="opacity-0" enter-active-class="transition-opacity duration-150" leave-active-class="transition-opacity duration-300">
        <p v-if="elements?.noticeFor(g.asset_id)" class="mt-2 text-xs text-content-tertiary" role="status" data-element-ref-notice>{{ elements?.noticeFor(g.asset_id) }}</p>
      </Transition>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive } from 'vue'
import Spinner from '../ui/Spinner.vue'
import Caret from '../ui/Caret.vue'
import SearchField from '../ui/SearchField.vue'
import ElementTile from './ElementTile.vue'
import { useViewport } from '../../composables/useViewport'
import { injectToolElements } from '../../composables/useToolElements'
import { shortCaptions } from '../../utils/elementSlots'

defineEmits<{ 'view-media': [mediaId: number] }>()

// One grid for every element tile: four square columns at every size.
const GRID = 'grid grid-cols-4 gap-2'
const SMALL = 4        // up to this many: one row, nothing to open
const FILTERABLE = 12  // more than this: a filter, and a window (or Show all on a phone)
const WINDOW_ROWS = 3
const PHONE_ROWS = 2

const elements = injectToolElements()
const working = computed(() => !!elements?.working.value)
const { width } = useViewport()
const phone = computed(() => width.value === 'narrow')
const opened = reactive<Record<number, boolean>>({})
const filters = reactive<Record<number, string>>({})
const showAll = reactive<Record<number, boolean>>({})

const groups = computed(() => {
  if (!elements) return []
  return elements.attached.value.flatMap(a => {
    const members = elements.membersFor(a.asset_id)
    if (!members.length) return []
    const captions = shortCaptions(members.map(m => m.title))
    const tiles = members.map((m, i) => ({ ...m, caption: captions[i], checked: elements.isChecked(a.asset_id, m.member_key) }))
    const lead = tiles.filter(t => t.checked)
    const browsable = tiles.length > SMALL
    const filterable = tiles.length > FILTERABLE
    const open = browsable ? !!opened[a.asset_id] : true
    // The filter narrows the images not in use; the ones in use always stay at the front.
    const query = filterable && open ? (filters[a.asset_id] || '').trim().toLowerCase() : ''
    const rest = tiles.filter(t => !t.checked && (!query
      || [t.title, t.usage_hint, ...(t.labels || [])].some(text => (text || '').toLowerCase().includes(query))))
    // While filtering, the matches drop the parts they all share too ("laughing" once
    // the filter is "laugh"), so what's left tells them apart.
    if (query && rest.length > 1) {
      const short = shortCaptions(rest.map(t => t.title))
      rest.forEach((t, i) => { t.caption = short[i] })
    }
    let shown = !browsable ? [...lead, ...tiles.filter(t => !t.checked)] : open ? [...lead, ...rest] : lead
    // Phone: no scrolling inside the drawer; two rows, then Show all.
    let clipped = false
    if (open && filterable && phone.value && !showAll[a.asset_id] && shown.length > PHONE_ROWS * 4) {
      shown = shown.slice(0, PHONE_ROWS * 4)
      clipped = true
    }
    return [{
      asset_id: a.asset_id, name: a.name, tiles, shown, rest, query, browsable, filterable, open, clipped,
      restTotal: lead.length + rest.length,
      windowed: open && filterable && !phone.value,
      inUse: lead.length,
      overridden: elements.hasOverrides(a.asset_id),
    }]
  })
})

function toggleOpen(g: { asset_id: number; open: boolean }) {
  opened[g.asset_id] = !g.open
}

// The scrolling window shows whole rows, measured per element from its own first tile, and
// fades its bottom edge while there's more below.
const heights = reactive<Record<number, number>>({})
const more = reactive<Record<number, boolean>>({})
const observed = new Map<number, HTMLElement>()
const idOf = new WeakMap<Element, number>()
const observer = typeof ResizeObserver !== 'undefined'
  ? new ResizeObserver(entries => { for (const e of entries) { const id = idOf.get(e.target); if (id != null) measure(id, e.target as HTMLElement) } })
  : null
function observe(id: number, el: HTMLElement | null) {
  const prev = observed.get(id)
  if (prev === el) return
  if (prev) observer?.unobserve(prev)
  if (el) { observed.set(id, el); idOf.set(el, id); observer?.observe(el); measure(id, el) } else observed.delete(id)
}
function measure(id: number, el: HTMLElement) {
  const tile = el.firstElementChild as HTMLElement | null
  if (!tile) return
  const gap = parseFloat(getComputedStyle(el).rowGap) || 8
  const h = Math.ceil(tile.getBoundingClientRect().height)
  const next = WINDOW_ROWS * h + (WINDOW_ROWS - 1) * gap
  if (Math.abs(next - (heights[id] || 0)) > 0.5) heights[id] = next
  more[id] = el.scrollHeight > el.clientHeight + el.scrollTop + 1
}
function onScroll(id: number, e: Event) {
  const el = e.target as HTMLElement
  more[id] = el.scrollHeight > el.clientHeight + el.scrollTop + 1
}
function windowStyle(id: number) {
  const style: Record<string, string> = {}
  if (heights[id]) style.maxHeight = `${heights[id]}px`
  if (more[id]) {
    const fade = 'linear-gradient(to bottom, black calc(100% - 20px), transparent)'
    style.maskImage = fade
    style.webkitMaskImage = fade
  }
  return style
}
onBeforeUnmount(() => observer?.disconnect())
</script>
