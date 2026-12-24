<template>
  <div class="job-tile group flex flex-col" :data-job-id="job.id">
    <!-- Artwork: natural aspect ratio at full rail width when dimensions are
         known (fit mode) — the image IS the tile, no matte letterbox. Falls
         back to the square matte until dims load / in cover mode. -->
    <div
      :class="[
        'jobs-tile relative w-full rounded-media overflow-hidden cursor-pointer bg-matte',
        naturalAspect === null ? 'aspect-square' : '',
        stripStateClass
      ]"
      :style="naturalAspect !== null ? { aspectRatio: String(naturalAspect) } : {}"
      @click="handleJobClick"
    >
    <!-- Video display: a static poster (the video's first-frame thumbnail) is
         shown by default; the real <video> is mounted only while the tile is
         hovered and torn down again on leave. Mounting a live <video> for every
         completed tile exhausts WebKit's media-element/decoder pool — the symptom
         is blank/flickering tiles that only paint on hover. Posters are cheap
         images, so offscreen previews hold no decoder. Mirrors VirtualMediaGrid. -->
    <div
      v-if="isVideo && getMediaHash(job.result_media_id)"
      class="absolute inset-0"
      draggable="true"
      data-touch-drag
      @mouseenter="activateVideo"
      @mouseleave="releaseVideo"
      @dragstart="onDragStart($event, job.result_media_id)"
      @dragend="handleDragEnd"
      @contextmenu.prevent="handleVideoContextMenu($event, job.result_media_id)"
    >
      <AppImage
        :src="getThumbnailUrl(getMediaHash(job.result_media_id), thumbnailSize, imageMode === 'fit' ? { mode: 'fit' } : {})"
        :alt="`Generated video ${job.id}`"
        :contain="imageMode === 'fit'"
        :has-alpha="false"
        container-class="w-full h-full"
        retry-on-error
        @load="onImageLoad"
      />
      <video
        v-if="videoActive"
        ref="videoEl"
        :class="['absolute inset-0 w-full h-full', imageMode === 'fit' ? 'object-contain' : 'object-cover']"
        muted
        playsinline
        preload="none"
        @error="handleVideoError"
      />
    </div>
    <!-- Image display. Fit mode shows the original full-resolution file — this is
         the user's review surface and must be sharp. Crop mode uses a bounded
         thumbnail for cover-cropped tiles. Unlike videos, images can render the
         original directly in fit mode, so they do.

         file-hash makes the URL content-addressed (MediaImage prefers it over
         media-id), which the slideshow already does. Media ids are recycled
         after a permanent delete, so an id-keyed URL can name different bytes
         than the browser has cached under it — that showed up here as tiles
         painting a deleted generation. media-id stays for drag/context-menu. -->
    <MediaImage
      v-else-if="!isVideo && job.result_media_id"
      :file-hash="getMediaHash(job.result_media_id) || undefined"
      :media-id="job.result_media_id"
      :asset-id="job.result_asset_id"
      :is-audio="isAudio"
      :thumbnail="imageMode !== 'fit'"
      :thumbnail-size="thumbnailSize"
      :alt="`Generated image ${job.id}`"
      :contain="imageMode === 'fit'"
      :has-alpha="mediaHasAlpha[job.result_media_id]"
      container-class="w-full h-full"
      @load="onImageLoad"
      @error="$emit('media-load-error', job.result_media_id)"
    />
    <div v-else-if="job.result_media_id" class="w-full h-full flex items-center justify-center bg-surface">
      <Spinner size="lg" />
    </div>
      <!-- Keep selection above the contact-sheet artwork. An inset ring on the
           tile itself paints below its media child and is nearly invisible. -->
      <div
        v-if="currentMediaId != null && job.result_media_id === currentMediaId"
        class="pointer-events-none absolute inset-0 z-chrome rounded-media ring-2 ring-inset ring-selection compact:hidden"
      />
      <!-- Compact rail (Stage) hides the marker strip below the tile — surface
           existing markers as small read-only badges so marked items stay
           findable in the strip. -->
      <MarkerBadges
        v-if="compactOverlays && tileMarkers.length > 0"
        :markers="tileMarkers"
        small
        class="absolute bottom-1 right-1 z-chrome pointer-events-none"
      />
      <!-- A clip's length, as library tiles show it (Stage's hero bar shows it there).
           Only video and audio carry one; it follows the result, not the tool. -->
      <TileChip
        v-if="!compactOverlays && videoLength"
        class="absolute top-1.5 right-1.5 z-chrome pointer-events-none"
      >{{ videoLength }}</TileChip>
      <div class="absolute bottom-0 left-0 right-0 p-4 bg-gradient-to-t from-black/80 to-transparent opacity-0 hover:opacity-100 transition-opacity pointer-events-none">
        <div class="text-xs text-white line-clamp-2">{{ getJobPrompt(job) }}</div>
      </div>
    </div>
    <!-- Control strip below the artwork, the same order as Stage's bar: markers and
         auto-trash left; generation time, then Fluent, Remix, Trash right.
         Ghost buttons on the rail surface — nothing occludes the image. -->
    <div v-if="!compactOverlays && job.result_media_id" class="flex items-center gap-0.5 pt-1 pb-3">
      <!-- Marker toggles -->
      <button
        v-for="marker in markers"
        :key="marker.id"
        @click.stop="$emit('toggle-marker', { mediaId: job.result_media_id, assetId: job.result_asset_id, marker })"
        :class="[
          'w-6 h-6 rounded-md flex items-center justify-center transition-colors hover:bg-overlay-subtle',
          hasMarker(job.result_media_id, marker.id) ? '' : 'text-content-muted/60 hover:text-content-secondary'
        ]"
        :style="hasMarker(job.result_media_id, marker.id) ? { color: marker.color } : {}"
        :title="hasMarker(job.result_media_id, marker.id) ? `Remove ${marker.name}` : `Add ${marker.name}`"
      >
        <span class="w-4 h-4 flex items-center justify-center icon-container" :class="hasMarker(job.result_media_id, marker.id) ? '' : 'marker-glyph-off'" v-html="sanitizeSvg(marker.icon_svg)" />
      </button>
      <!-- Auto-trash sits with the markers: something attached to the image, which you
           switch off (Keep) by clicking it. Just the clock, in a marker's box; the time
           left shows only in the last hour, in red. -->
      <button
        v-if="job.expires_at && formatRemainingTime(job.expires_at)"
        type="button"
        :class="[
          'h-6 min-w-6 rounded-md flex items-center justify-center transition-colors hover:bg-overlay-subtle',
          expiresSoon ? 'pr-1.5 text-red-400' : 'text-amber-400'
        ]"
        :title="`Auto-trash in ${formatRemainingTime(job.expires_at)} · click to keep`"
        :aria-label="`Auto-trash in ${formatRemainingTime(job.expires_at)}. Keep`"
        data-keep-button
        @click.stop="keepAsset(job.result_asset_id)"
      >
        <span class="w-6 h-6 flex items-center justify-center"><ClockIcon class="w-4 h-4" aria-hidden="true" /></span>
        <span v-if="expiresSoon" class="-ml-0.5 text-[11px] font-mono tabular-nums leading-none">{{ formatRemainingTime(job.expires_at) }}</span>
      </button>
      <div class="flex-1" />
      <!-- Details: generation time in the tooltip; click opens generation details -->
      <button
        @click.stop="$emit('show-job-info', job)"
        class="w-6 h-6 rounded-md flex items-center justify-center text-content-muted/60 hover:text-content hover:bg-overlay-subtle transition-colors"
        :title="getGenerationTime(job) ? `Generated in ${getGenerationTime(job)}s · click for details` : 'Generation details'"
        aria-label="Generation details"
        data-info-button
      >
        <InformationCircleIcon class="w-4 h-4" aria-hidden="true" />
      </button>
      <!-- Fluent (Tool View only): use parts of what this image drew in the prompt. -->
      <button
        v-if="use?.can(job)"
        type="button"
        class="w-6 h-6 rounded-md flex items-center justify-center text-content-muted/60 hover:text-content hover:bg-overlay-subtle transition-colors"
        title="Use in your prompt"
        aria-label="Use in your prompt"
        aria-haspopup="menu"
        data-use-button
        @click.stop="openUse"
      >
        <FluentIcon class="w-4 h-4" />
      </button>
      <button
        @click.stop="$emit('remix-media', job.result_media_id)"
        class="w-6 h-6 rounded-md flex items-center justify-center text-content-muted/60 hover:text-content hover:bg-overlay-subtle transition-colors"
        title="Remix: load this image's settings"
      >
        <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-4 h-4">
          <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 12c0-1.232-.046-2.453-.138-3.662a4.006 4.006 0 0 0-3.7-3.7 48.678 48.678 0 0 0-7.324 0 4.006 4.006 0 0 0-3.7 3.7c-.017.22-.032.441-.046.662M19.5 12l3-3m-3 3-3-3m-12 3c0 1.232.046 2.453.138 3.662a4.006 4.006 0 0 0 3.7 3.7 48.656 48.656 0 0 0 7.324 0 4.006 4.006 0 0 0 3.7-3.7c.017-.22.032-.441.046-.662M4.5 12l3 3m-3-3-3 3" />
        </svg>
      </button>
      <button
        @click.stop="$emit('trash-media', { mediaId: job.result_media_id, assetId: job.result_asset_id, permanent: isPermanentDeleteEvent($event) })"
        v-bind="trashHoverHandlers"
        class="w-6 h-6 rounded-md flex items-center justify-center transition-colors"
        :class="trashArmed ? 'bg-red-600 text-white' : 'text-content-muted/60 hover:text-red-400 hover:bg-red-500/10'"
        :title="trashArmed ? 'Delete permanently' : 'Move to trash'"
      >
        <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-4 h-4">
          <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
        </svg>
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import TileChip from '../media/TileChip.vue'
import { formatClipLength } from '../../utils/runTime'
import { isPermanentDeleteEvent, usePermanentDeleteHover } from '../../composables/usePermanentDeleteModifier'
import { ref, computed, inject, nextTick, onBeforeUnmount, onDeactivated } from 'vue'
import { RESULT_USE } from '../../composables/resultUse'
import { ClockIcon, InformationCircleIcon } from '@heroicons/vue/24/solid'
import FluentIcon from '../icons/FluentIcon.vue'
import { keepAsset } from '../../utils/keepAsset'
import { useExpirationClock } from '../../composables/useExpirationClock'
import { MediaImage, AppImage } from '../media'
import { useManagedMediaElement } from '../../composables/useMediaPlayback'
import MarkerBadges from '../MarkerBadges.vue'
import Spinner from '../ui/Spinner.vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { createDragPreview, handleDragEnd } from '../../composables/useDragPreview'
import { sanitizeSvg } from '../../utils/sanitizeHtml'
import { MseLoopPlayback } from '../../utils/mseLoopPlayback'

interface Job {
  id: number
  status: string
  result_media_id?: number
  result_asset_id?: number
  expires_at?: string
  parameters?: string
}
interface Marker { id: number; name: string; color: string; icon_svg: string }

const props = withDefaults(defineProps<{
  job: Job
  isVideo?: boolean
  isAudio?: boolean
  imageMode?: 'cover' | 'fit'
  markers?: Marker[]
  mediaMarkers?: Record<number, Marker[]>
  mediaHashes?: Record<number, string>
  mediaHasAlpha?: Record<number, boolean>
  mediaGenerationTimes?: Record<number, number>
  mediaDurations?: Record<number, number>
  currentMediaId?: number | null
  compactOverlays?: boolean
  thumbnailSize?: number
  // Full media records by id (width/height) — lets fit-mode tiles reserve
  // their exact natural aspect box instead of letterboxing on a square matte.
  mediaData?: Record<number, any>
}>(), {
  isVideo: false,
  isAudio: false,
  imageMode: 'cover',
  markers: () => [],
  mediaMarkers: () => ({}),
  mediaHashes: () => ({}),
  mediaHasAlpha: () => ({}),
  mediaGenerationTimes: () => ({}),
  mediaDurations: () => ({}),
  currentMediaId: null,
  compactOverlays: false,
  thumbnailSize: 256,
  mediaData: () => ({}),
})
const videoLength = computed(() => formatClipLength(props.job.result_media_id ? props.mediaDurations[props.job.result_media_id] : null))

// Phone strip (the results filmstrip): the current tile wears the shared strip
// ring, the others a restrained dim. Desktop tiles keep their inset ring overlay.
const stripStateClass = computed(() => {
  if (props.currentMediaId == null) return ''
  // Literal classes (the strip tokens in utils/filmstrip.ts, phone-only).
  return props.job.result_media_id === props.currentMediaId
    ? 'compact:ring-2 compact:ring-selection compact:ring-offset-2 compact:ring-offset-matte'
    : 'compact:opacity-80 compact:hover:opacity-100'
})

// Natural width/height ratio for the fit-mode tile box; null (→ square matte
// fallback) in cover mode or for audio. Sources, most→least authoritative:
// the media record's dims, the loaded image's natural dims, then the job's
// requested width/height (the jobs list inlines hashes but not dims, so the
// request params carry the box until a pixel-true source arrives).
const loadedAspect = ref<number | null>(null)
function onImageLoad(e: Event) {
  const img = e?.target as HTMLImageElement | null
  if (img?.naturalWidth && img?.naturalHeight) {
    loadedAspect.value = img.naturalWidth / img.naturalHeight
  }
}
const paramAspect = computed<number | null>(() => {
  try {
    const p = props.job.parameters ? JSON.parse(props.job.parameters) : null
    return p?.width && p?.height ? p.width / p.height : null
  } catch { return null }
})
const naturalAspect = computed<number | null>(() => {
  if (props.imageMode !== 'fit' || props.isAudio) return null
  const m = props.job.result_media_id ? props.mediaData[props.job.result_media_id] : null
  if (m?.width && m?.height) return m.width / m.height
  return loadedAspect.value ?? paramAspect.value
})

const emit = defineEmits<{
  (e: 'job-click', job: Job): void
  (e: 'toggle-marker', data: { mediaId: number, assetId?: number, marker: Marker }): void
  (e: 'show-job-info', job: Job): void
  (e: 'media-load-error', mediaId: number): void
  (e: 'trash-media', data: { mediaId: number, assetId?: number, permanent?: boolean }): void
  (e: 'remix-media', mediaId: number): void
}>()

// Alt (Option on macOS) over the trash button: Delete permanently.
const { armed: trashArmed, hoverHandlers: trashHoverHandlers } = usePermanentDeleteHover()

const { getMediaFileUrl, getThumbnailUrl, getMseLoopUrls } = useMediaApi()
const { formatRemainingTime } = useExpirationClock()
// Last hour: the countdown shows next to the clock (formatRemainingTime gives minutes then).
const expiresSoon = computed(() => /^\d+m$/.test(formatRemainingTime(props.job.expires_at) ?? ''))
const contextMenu = useMediaContextMenu()
// Tool View's Use, for images made from slots: the list hangs from its button in the strip.
const use = inject(RESULT_USE, null)
function openUse(e: MouseEvent) {
  use?.open(props.job, e.currentTarget as Element)
}

function getMediaHash(mediaId?: number): string { return (mediaId && props.mediaHashes[mediaId]) || '' }

// Hover-gated video playback. A live <video> per completed tile would pile up
// against WebKit's media-element/decoder budget, so the real element is mounted
// only while hovered and fully released on leave/unmount — at most one tile ever
// holds a decoding video. The poster (first-frame thumbnail) carries the resting
// state. Debounced so flicking the cursor across the strip allocates nothing.
const videoEl = ref<HTMLVideoElement | null>(null)
useManagedMediaElement(videoEl)
const videoActive = ref(false)
let hoverTimer: ReturnType<typeof setTimeout> | null = null
let msePlayback: MseLoopPlayback | null = null
let nativeFallbackActive = false

async function activateVideo() {
  if (hoverTimer) clearTimeout(hoverTimer)
  hoverTimer = setTimeout(async () => {
    hoverTimer = null
    const hash = getMediaHash(props.job.result_media_id)
    if (!hash) return
    videoActive.value = true            // mount the <video>
    await nextTick()
    const v = videoEl.value
    if (!v || !videoActive.value) return // left during mount
    msePlayback = new MseLoopPlayback(v, getMseLoopUrls(hash), {
      applyFaceCrop: props.imageMode !== 'fit',
      initialLoops: 3,
      appendLoops: 2,
      bufferAheadLoops: 1,
      retainBehindLoops: 1,
      onError: (error: unknown) => {
        // MSE preparation is an enhancement, not proof that the underlying
        // media disappeared. Falling through to media-load-error here removes
        // the job's hash from ToolView and makes the tile evaporate on hover.
        // Use the original file as a normal looping preview instead.
        if (!videoActive.value || videoEl.value !== v) return
        console.warn('[JobTile] Seamless hover preview failed, using native playback:', error)
        msePlayback?.destroy()
        msePlayback = null
        nativeFallbackActive = true
        v.src = getMediaFileUrl(hash)
        v.loop = true
        void v.play().catch(() => {})
      },
    })
    void msePlayback.start().catch(() => {})
  }, 150)
}

function releaseVideo() {
  if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null }
  msePlayback?.destroy()
  msePlayback = null
  nativeFallbackActive = false
  videoActive.value = false             // unmount the <video>
}

function handleVideoError() {
  // MSE can report a media-element error before its controller invokes
  // onError. Only a failure of the original-file fallback means this media is
  // genuinely unavailable and should be removed from the display state.
  if (nativeFallbackActive) emit('media-load-error', props.job.result_media_id!)
}

onBeforeUnmount(releaseVideo)
onDeactivated(releaseVideo)
const tileMarkers = computed<Marker[]>(() =>
  props.job.result_media_id ? (props.mediaMarkers[props.job.result_media_id] || []) : []
)
function hasMarker(mediaId: number, markerId: number): boolean {
  return (props.mediaMarkers[mediaId] || []).some(m => m.id === markerId)
}
function getGenerationTime(job: Job): number | null {
  if (!job.result_media_id) return null
  const time = props.mediaGenerationTimes[job.result_media_id]
  return time ? Math.round(time * 10) / 10 : null
}
function getJobPrompt(job: Job): string {
  try { return job.parameters ? (JSON.parse(job.parameters).prompt || '') : '' } catch { return '' }
}
function handleJobClick() {
  if (props.job.status === 'completed' || props.job.status === 'failed') emit('job-click', props.job)
}
function onDragStart(event: DragEvent, mediaId?: number) {
  if (!mediaId) return
  createDragPreview(event, getThumbnailUrl(mediaId, 128), mediaId, undefined, props.isVideo)
  if (event.dataTransfer && props.job.result_asset_id) {
    event.dataTransfer.setData('application/x-stimma-assets', JSON.stringify({
      items: [{ asset_id: props.job.result_asset_id, revision_id: null, media_id: mediaId }]
    }))
  }
}
function handleVideoContextMenu(event: MouseEvent, mediaId?: number) {
  if (mediaId) contextMenu.show({
    event,
    mediaId,
    assetId: props.job.result_asset_id,
    fileHash: props.mediaHashes[mediaId],
  })
}
</script>
