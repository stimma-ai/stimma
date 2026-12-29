<template>
  <!-- One library clip as a line you can play where it stands: play button,
       waveform, time. Nothing here opens or chooses anything. A click on the
       waveform plays from that point. -->
  <div class="flex min-w-0 items-center gap-2.5" data-testid="audio-clip" @click.stop>
    <button
      type="button"
      class="flex h-9 w-9 flex-none items-center justify-center rounded-full transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 ring-offset-1 ring-offset-surface coarse:h-11 coarse:w-11"
      :class="isPlaying ? 'bg-accent text-accent-on hover:bg-accent/90' : 'bg-overlay-light text-content hover:bg-overlay-medium'"
      :aria-label="`${isPlaying ? 'Pause' : 'Play'}${name ? ` ${name}` : ''}`"
      :title="isPlaying ? 'Pause' : 'Play'"
      @click="togglePlay"
    >
      <PauseIcon v-if="isPlaying" class="h-4 w-4" />
      <PlayIcon v-else class="ml-0.5 h-4 w-4" />
    </button>
    <div ref="bandRef" class="relative h-9 min-w-0 flex-1 cursor-pointer overflow-hidden rounded-media bg-matte coarse:h-11" @click="playFrom" @contextmenu="onContextMenu">
      <MediaImage
        :media-id="mediaId"
        is-audio
        :thumbnail-size="512"
        :enable-context-menu="false"
        container-class="h-full w-full"
        img-class="h-full w-full !object-fill"
      />
      <span class="pointer-events-none absolute inset-y-0 left-0 bg-accent/15" :style="{ width: `${progress}%` }"></span>
      <span v-if="progress > 0" class="pointer-events-none absolute inset-y-0 w-0.5 bg-content" :style="{ left: `${progress}%` }"></span>
    </div>
    <span v-if="failed" role="status" class="flex-none text-xs text-red-400">Can't play</span>
    <span v-else class="min-w-[2.5em] flex-none text-right font-mono text-[11px] tabular-nums" :class="started ? 'text-content' : 'text-content-muted'">{{ formatClock(started ? currentTime : effectiveDuration) }}</span>
    <!-- With the length already known, nothing loads until it is played. -->
    <audio ref="audioRef" class="hidden" :src="src" :preload="needsLength ? 'metadata' : 'none'" v-on="clipEvents" />
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { PauseIcon, PlayIcon } from '@heroicons/vue/24/solid'
import { MediaImage } from '../media'
import { useMediaApi } from '../../composables/useMediaApi'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { useMediaState } from '../../composables/useMediaState'
import { formatClock, useInlineClip } from '../../composables/useInlineClip'

const props = withDefaults(defineProps<{
  mediaId: number
  /** What the clip is called, for the play button's label. */
  name?: string
  enableContextMenu?: boolean
  /** Listened to as @open: the clip's menu then offers the full view. */
  onOpen?: () => void
}>(), { name: '', enableContextMenu: true })

const { getMediaFileUrl } = useMediaApi()
const contextMenu = useMediaContextMenu()
const { mediaState, loadStateForMedia } = useMediaState()
// The media facts came back without a length, so the file itself has to say.
const needsLength = ref(false)
watch(() => props.mediaId, async id => {
  needsLength.value = false
  await loadStateForMedia([id])
  if (id === props.mediaId) needsLength.value = !mediaState.value[id]?.duration
}, { immediate: true })
const src = computed(() => getMediaFileUrl(props.mediaId))
const duration = computed<number | null>(() => mediaState.value[props.mediaId]?.duration ?? null)

const audioRef = ref<HTMLAudioElement | null>(null)
const bandRef = ref<HTMLElement | null>(null)
const { isPlaying, failed, currentTime, effectiveDuration, progress, play, togglePlay, seekTo, clipEvents } =
  useInlineClip(audioRef, () => duration.value)
// The clip's length at rest, the position once it has started.
const started = computed(() => isPlaying.value || currentTime.value > 0)

function onContextMenu(event: MouseEvent) {
  if (!props.enableContextMenu) return
  contextMenu.show({ event, mediaId: props.mediaId, assetId: mediaState.value[props.mediaId]?.asset_id, onOpen: props.onOpen })
}

function playFrom(event: MouseEvent) {
  if (!bandRef.value) return
  const rect = bandRef.value.getBoundingClientRect()
  seekTo((event.clientX - rect.left) / rect.width)
  if (!isPlaying.value) void play()
}
</script>
