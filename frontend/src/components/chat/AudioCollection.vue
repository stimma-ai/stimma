<script setup>
// An agent's audio results in chat: a list you listen to where it stands. Each
// clip is one line (play, waveform, time) with its actions at the end; the full
// view is one of those actions, never what a click on the clip does.
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  ArrowsPointingOutIcon, EllipsisHorizontalIcon, InformationCircleIcon, TrashIcon, XMarkIcon,
} from '@heroicons/vue/24/outline'
import Button from '../ui/Button.vue'
import IconButton from '../ui/IconButton.vue'
import Tooltip from '../ui/Tooltip.vue'
import AudioClip from '../viewers/AudioClip.vue'
import ChatAddIcon from './ChatAddIcon.vue'
import { CHAT_MEDIA_COLLECTIONS } from '../../composables/useChatMediaCollections'
import { useMarkers } from '../../composables/useMarkers'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { useMediaState } from '../../composables/useMediaState'
import { useViewport } from '../../composables/useViewport'
import { sanitizeSvg } from '../../utils/sanitizeHtml'

const props = defineProps({
  rows: { type: Array, required: true },
  itemId: { type: Number, required: true },
  title: { type: String, default: '' },
  showRole: { type: String, default: null },
  failedCount: { type: Number, default: 0 },
  // An open-ended run still going: a folded list shows its newest clips.
  newest: { type: Boolean, default: false },
})
const emit = defineEmits(['view-image', 'retry', 'cancel', 'retry-all', 'show-job-info'])

const FOLDED = 8

const collections = inject(CHAT_MEDIA_COLLECTIONS)
const { selection } = collections
const contextMenu = useMediaContextMenu()
const { isCompact } = useViewport()
const { mediaState, init: initMediaState, loadStateForMedia } = useMediaState()
const { availableMarkers, init: initMarkers, loadMarkersForMedia, hasMarker } = useMarkers()

const expanded = ref(false)
const count = computed(() => props.rows.length)
const running = row => ['pending', 'generating'].includes(row.output?.status)
const runningCount = computed(() => props.rows.filter(running).length)
const doneCount = computed(() => props.rows.filter(row => row.output?.status === 'complete').length)
const hasHeader = computed(() => !!props.title || count.value > 1 || props.showRole === 'intermediate' || props.failedCount > 0)
const isTrashed = row => {
  const known = mediaState.value[row.output?.media_id]
  return known ? !!known.deleted_at : row.output?.status === 'trashed'
}
const isPlayable = row => !!row.output?.media_id && !row.output.deleted && !isTrashed(row)
const universe = computed(() => props.rows.filter(isPlayable).map(row => row.output.media_id))
const selecting = computed(() => selection.selecting.value && selection.owner.value === props.itemId)
const isPicked = id => selection.owner.value === props.itemId && selection.ids.has(id)

const shown = computed(() => {
  const all = props.rows.map((row, index) => ({
    row,
    index,
    mediaId: row.output?.media_id ?? null,
    name: row.input?.label || (count.value > 1 ? `Clip ${index + 1}` : ''),
  }))
  if (expanded.value || all.length <= FOLDED) return all
  return props.newest ? all.slice(-FOLDED) : all.slice(0, FOLDED)
})

const markersOn = id => availableMarkers.value.filter(marker => hasMarker(id, marker.id))
watch(universe, ids => {
  if (!ids.length) return
  void loadMarkersForMedia(ids)
  void loadStateForMedia(ids)
}, { immediate: true })
onMounted(() => { initMediaState(); void initMarkers() })

function toggleAttached(id) {
  collections.isAttached(id) ? collections.detach(id) : collections.attach([id])
}
function toggle(id, event) {
  selection.toggle(props.itemId, id, universe.value, event?.shiftKey)
}
function menuFor({ mediaId: id, index }) {
  return {
    ...collections.menuTarget(props.itemId, id),
    onOpen: () => emit('view-image', id, index),
    onSelect: count.value > 1 && !isPicked(id) ? () => toggle(id) : undefined,
  }
}
function openMenu(event, entry) {
  event.stopPropagation()
  const rect = event.currentTarget.getBoundingClientRect()
  contextMenu.showAt({ x: rect.right, y: rect.bottom + 4, ...menuFor(entry) })
}
function onContextMenu(event, entry) {
  if (!isPlayable(entry.row)) return
  event.preventDefault()
  event.stopPropagation()
  contextMenu.show({ event, ...menuFor(entry) })
}
onBeforeUnmount(collections.registerRows(props.itemId, () => props.rows))
</script>

<template>
  <section
    class="media-display w-full max-w-[640px] rounded-lg bg-surface compact:max-w-none"
    :aria-label="title || 'Audio'"
    data-testid="audio-collection"
    :data-collection-item="itemId"
  >
    <header v-if="hasHeader" class="flex min-h-10 items-center gap-2 px-3 pt-1">
      <span v-if="title" class="min-w-0 truncate text-sm font-medium leading-snug text-content-secondary" :title="title">{{ title }}</span>
      <span v-if="count > 1" class="flex-none font-mono text-xs tabular-nums text-content-muted">{{ count }}</span>
      <span v-if="runningCount" class="flex flex-none items-center gap-1.5 text-xs text-content-tertiary">
        <span class="h-1.5 w-1.5 animate-pulse-soft rounded-full bg-blue-500"></span>
        <span class="font-mono tabular-nums">{{ doneCount }} done</span>
      </span>
      <button
        v-else-if="failedCount > 1"
        type="button"
        class="flex-none rounded-md px-1.5 py-0.5 text-xs text-red-400 transition-colors hover:bg-red-500/10 coarse:min-h-11"
        @click="$emit('retry-all')"
      >Retry failed ({{ failedCount }})</button>
      <span
        v-if="showRole === 'intermediate'"
        class="flex-none text-[11px] text-content-muted"
        title="Kept with this chat, but not added to All Assets"
      >Working result</span>
    </header>

    <ol class="flex flex-col p-1.5" :class="hasHeader ? 'pt-0' : ''">
      <li
        v-for="entry in shown"
        :key="entry.row.id ?? entry.index"
        class="rounded-md px-1.5 py-1.5 transition-colors"
        :class="isPicked(entry.mediaId) ? 'bg-selection/15' : ''"
        data-testid="audio-row"
        @contextmenu="onContextMenu($event, entry)"
      >
        <div v-if="entry.row.input?.label" class="mb-1 truncate text-sm text-content">{{ entry.row.input.label }}</div>
        <div class="flex min-h-9 items-center gap-2 coarse:min-h-11">
          <button
            v-if="selecting && isPlayable(entry.row)"
            type="button"
            role="checkbox"
            :aria-checked="isPicked(entry.mediaId)"
            :aria-label="`Select ${entry.name}`"
            class="flex w-5 flex-none items-center justify-center self-stretch"
            @click="toggle(entry.mediaId, $event)"
          >
            <span class="flex h-5 w-5 items-center justify-center rounded-md border-2" :class="isPicked(entry.mediaId) ? 'border-selection bg-selection' : 'border-edge-strong'">
              <svg v-if="isPicked(entry.mediaId)" class="h-3.5 w-3.5 text-white" fill="none" viewBox="0 0 24 24" stroke-width="3" stroke="currentColor" data-stroke="own"><path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12.75l6 6 9-13.5" /></svg>
            </span>
          </button>
          <span v-else-if="count > 1" class="w-5 flex-none text-center font-mono text-xs tabular-nums text-content-muted">{{ entry.index + 1 }}</span>

          <template v-if="isPlayable(entry.row)">
            <AudioClip class="flex-1" :media-id="entry.mediaId" :name="entry.name" :enable-context-menu="false" />
            <span v-if="markersOn(entry.mediaId).length" class="flex flex-none gap-0.5">
              <span
                v-for="marker in markersOn(entry.mediaId)"
                :key="marker.id"
                class="icon-container flex h-4 w-4 items-center justify-center"
                :style="{ color: marker.color }"
                :title="marker.name"
                v-html="sanitizeSvg(marker.icon_svg)"
              />
            </span>
            <div class="-ml-1 flex flex-none items-center">
              <Tooltip v-if="collections.canAttach.value" :text="collections.isAttached(entry.mediaId) ? 'In your message' : 'Add to message'">
                <IconButton
                  :aria-label="collections.isAttached(entry.mediaId) ? 'Remove from message' : 'Add to message'"
                  :class="collections.isAttached(entry.mediaId) ? '!text-accent-hi' : ''"
                  @click.stop="toggleAttached(entry.mediaId)"
                >
                  <ChatAddIcon :checked="collections.isAttached(entry.mediaId)" class="h-[18px] w-[18px]" />
                </IconButton>
              </Tooltip>
              <Tooltip v-if="entry.row.output.job_id && !isCompact" text="Generation details">
                <IconButton aria-label="Generation details" @click.stop="$emit('show-job-info', entry.row.output.job_id)">
                  <InformationCircleIcon class="h-4 w-4" />
                </IconButton>
              </Tooltip>
              <Tooltip v-if="!isCompact" text="Open full view">
                <IconButton aria-label="Open full view" @click.stop="$emit('view-image', entry.mediaId, entry.index)">
                  <ArrowsPointingOutIcon class="h-4 w-4" />
                </IconButton>
              </Tooltip>
              <IconButton aria-label="More actions" @click="openMenu($event, entry)">
                <EllipsisHorizontalIcon class="h-4 w-4" />
              </IconButton>
            </div>
          </template>

          <template v-else-if="running(entry.row)">
            <span class="flex h-9 min-w-0 flex-1 items-center gap-2.5 rounded-media bg-matte px-3 text-xs text-content-muted">
              <span class="h-1.5 w-1.5 flex-none rounded-full" :class="entry.row.output.status === 'generating' ? 'animate-pulse-soft bg-blue-500' : 'bg-zinc-500'"></span>
              {{ entry.row.output.status === 'generating' ? 'Generating…' : 'Waiting' }}
            </span>
            <IconButton v-if="entry.row.output.job_id" aria-label="Cancel" title="Cancel" @click="$emit('cancel', entry.row.id)">
              <XMarkIcon class="h-4 w-4" />
            </IconButton>
          </template>

          <template v-else-if="entry.row.output?.status === 'failed'">
            <span class="min-w-0 flex-1 truncate text-xs text-red-400" :title="entry.row.output.error || undefined">{{ entry.row.output.error_summary || entry.row.output.error || 'Failed' }}</span>
            <Button v-if="entry.row.output.job_id" variant="secondary" size="sm" @click="$emit('retry', entry.row.id)">Retry</Button>
          </template>

          <span v-else class="flex min-w-0 flex-1 items-center gap-1.5 text-xs text-content-muted">
            <TrashIcon v-if="entry.row.output?.status !== 'cancelled'" class="h-4 w-4" />
            {{ entry.row.output?.status === 'cancelled' ? 'Cancelled' : 'Deleted' }}
          </span>
        </div>
      </li>
    </ol>
    <button
      v-if="count > FOLDED"
      type="button"
      class="mx-3 mb-2 text-xs text-content-tertiary transition-colors hover:text-content-secondary coarse:min-h-11"
      @click="expanded = !expanded"
    >{{ expanded ? 'Show fewer' : `Show all ${count}` }}</button>
  </section>
</template>
