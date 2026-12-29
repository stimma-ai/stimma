<template>
  <!-- Options you play. Playing and answering are separate controls: the clip
       only plays, and only Choose answers. Audio is a line per option; video
       sits side by side so takes can be compared. -->
  <ol class="flex max-w-full" :class="tiled ? 'flex-wrap items-start gap-2' : 'w-[560px] flex-col gap-1'">
    <li
      v-for="(opt, index) in options"
      :key="index"
      class="flex gap-2 rounded-lg border"
      :class="[
        tiled ? 'w-[286px] max-w-full flex-col-reverse justify-end p-1.5' : 'flex-col px-3 py-2',
        selectedLabel === opt.label ? 'border-selection/40 bg-selection/15' : 'border-transparent',
      ]"
      data-testid="ask-clip-option"
    >
      <div class="flex items-start gap-2">
        <span class="mt-px w-5 flex-none font-mono text-sm text-content-muted">{{ index + 1 }}.</span>
        <div class="min-w-0 flex-1">
          <div class="text-sm font-medium text-content">{{ opt.label }}</div>
          <div v-if="opt.description" class="mt-0.5 text-xs leading-snug text-content-muted">{{ opt.description }}</div>
        </div>
        <Button
          variant="secondary"
          size="sm"
          class="flex-none !bg-overlay-light hover:!bg-overlay-medium"
          :aria-label="`Choose ${opt.label}`"
          @click="$emit('select', opt.label)"
        >{{ selectedLabel === opt.label ? 'Chosen' : 'Choose' }}</Button>
      </div>
      <div v-if="opt.media_id" :class="tiled ? '' : 'pl-7 compact:pl-0'">
        <VideoClip v-if="isVideoMedia(opt.media_id)" :key="opt.media_id" :media-id="opt.media_id" :name="opt.label" @open="$emit('view-image', opt.media_id)" />
        <AudioClip v-else-if="isAudioMedia(opt.media_id)" :key="opt.media_id" :media-id="opt.media_id" :name="opt.label" @open="$emit('view-image', opt.media_id)" />
        <button
          v-else
          type="button"
          class="h-24 w-24 overflow-hidden rounded-media bg-matte"
          title="View larger"
          @click="$emit('view-image', opt.media_id)"
        >
          <MediaImage :media-id="opt.media_id" :thumbnail-size="256" contain container-class="h-full w-full" />
        </button>
      </div>
    </li>
  </ol>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { MediaImage } from '../media'
import Button from '../ui/Button.vue'
import AudioClip from '../viewers/AudioClip.vue'
import VideoClip from '../viewers/VideoClip.vue'
import { usePlayableMedia } from '../../composables/usePlayableMedia'

const props = defineProps<{
  options: { label: string; description?: string; media_id?: number }[]
  selectedLabel?: string | null
}>()
defineEmits<{
  (e: 'select', label: string): void
  (e: 'view-image', mediaId: number): void
}>()

const { isAudioMedia, isVideoMedia } = usePlayableMedia(() => props.options.map(opt => opt.media_id))
const tiled = computed(() => !props.options.some(opt => isAudioMedia(opt.media_id)))
</script>
