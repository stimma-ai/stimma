<template>
  <!-- One library video you can play where it stands, with sound. A click plays
       or pauses it and the bar along the bottom moves through it; nothing here
       chooses anything, and the full view has its own button. -->
  <div class="group/clip relative max-w-full overflow-hidden rounded-media bg-matte" :style="{ width: `${width}px`, aspectRatio: ratio }" data-testid="video-clip" @click.stop>
    <MediaImage :media-id="mediaId" :thumbnail-size="512" contain background-class="bg-matte" container-class="h-full w-full" />
    <video
      ref="videoRef"
      class="pointer-events-none absolute inset-0 h-full w-full bg-matte object-contain"
      :class="started ? '' : 'invisible'"
      :src="src"
      preload="none"
      playsinline
      v-on="clipEvents"
    />
    <button
      type="button"
      class="absolute inset-0 flex items-center justify-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset ring-accent/60"
      :aria-label="`${isPlaying ? 'Pause' : 'Play'}${name ? ` ${name}` : ''}`"
      @click="togglePlay"
      @contextmenu="onContextMenu"
    >
      <span
        class="flex h-11 w-11 items-center justify-center rounded-full bg-black/60 text-white backdrop-blur-md transition-opacity duration-150"
        :class="isPlaying ? 'opacity-0 group-hover/clip:opacity-100 [[data-pointer=coarse]_&]:opacity-0' : ''"
      >
        <PauseIcon v-if="isPlaying" class="h-5 w-5" />
        <PlayIcon v-else class="ml-0.5 h-5 w-5" />
      </span>
    </button>
    <span v-if="failed" role="status" class="pointer-events-none absolute inset-x-0 bottom-3 text-center text-xs text-red-400">Can't play</span>
    <span v-else-if="effectiveDuration" class="pointer-events-none absolute bottom-2.5 left-1.5 rounded bg-black/60 px-1.5 py-0.5 font-mono text-[10px] leading-none tabular-nums text-white">{{ formatClock(started ? currentTime : effectiveDuration) }}</span>
    <button
      type="button"
      class="absolute right-1 top-1 flex h-7 w-7 items-center justify-center rounded-md bg-black/55 text-white opacity-0 transition-opacity duration-150 hover:bg-black/75 focus-visible:opacity-100 group-hover/clip:opacity-100 coarse:h-11 coarse:w-11 [[data-pointer=coarse]_&]:opacity-100"
      title="Open full view"
      :aria-label="`Open full view${name ? ` of ${name}` : ''}`"
      @click="openFull"
    >
      <ArrowsPointingOutIcon class="h-4 w-4" />
    </button>
    <div v-if="started" ref="barRef" class="absolute inset-x-0 bottom-0 flex h-3 cursor-pointer items-end" data-testid="video-clip-bar" @click="seekFromBar">
      <span class="block h-1 w-full bg-white/25"><span class="block h-full bg-accent" :style="{ width: `${progress}%` }"></span></span>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { ArrowsPointingOutIcon } from '@heroicons/vue/24/outline'
import { PauseIcon, PlayIcon } from '@heroicons/vue/24/solid'
import { MediaImage } from '../media'
import { useMediaApi } from '../../composables/useMediaApi'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { useMediaState } from '../../composables/useMediaState'
import { formatClock, useInlineClip } from '../../composables/useInlineClip'

const props = withDefaults(defineProps<{
  mediaId: number
  /** What the clip is called, for its buttons' labels. */
  name?: string
}>(), { name: '' })
const emit = defineEmits<{ (e: 'open'): void }>()

const { getMediaFileUrl } = useMediaApi()
const contextMenu = useMediaContextMenu()
const { mediaState, loadStateForMedia } = useMediaState()
void loadStateForMedia([props.mediaId])
const facts = computed(() => mediaState.value[props.mediaId])
const src = computed(() => getMediaFileUrl(props.mediaId))
// The video's own shape within reason; an upright one gets a narrower tile.
const ratio = computed(() => (facts.value?.width && facts.value?.height
  ? Math.max(9 / 16, Math.min(16 / 9, facts.value.width / facts.value.height))
  : 16 / 9))
const width = computed(() => (ratio.value < 1 ? 180 : 272))

const videoRef = ref<HTMLVideoElement | null>(null)
const barRef = ref<HTMLElement | null>(null)
const { isPlaying, failed, currentTime, effectiveDuration, progress, togglePlay, seekTo, clipEvents } =
  useInlineClip(videoRef, () => facts.value?.duration)
const started = computed(() => !failed.value && (isPlaying.value || currentTime.value > 0))

function seekFromBar(event: MouseEvent) {
  if (!barRef.value) return
  const rect = barRef.value.getBoundingClientRect()
  seekTo((event.clientX - rect.left) / rect.width)
}
function openFull() {
  videoRef.value?.pause()
  emit('open')
}
function onContextMenu(event: MouseEvent) {
  contextMenu.show({ event, mediaId: props.mediaId, assetId: facts.value?.asset_id })
}
</script>
