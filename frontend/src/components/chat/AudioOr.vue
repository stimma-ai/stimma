<template>
  <!-- Library media named in a message: audio plays in place, anything else is
       the slot's own tile. -->
  <AudioClip v-if="isAudioMedia(mediaId)" v-bind="$attrs" class="max-w-full" :media-id="mediaId!" />
  <slot v-else />
</template>

<script setup lang="ts">
import AudioClip from '../viewers/AudioClip.vue'
import { usePlayableMedia } from '../../composables/usePlayableMedia'

defineOptions({ inheritAttrs: false })
const props = defineProps<{ mediaId?: number | null }>()
const { isAudioMedia } = usePlayableMedia(() => [props.mediaId])
</script>
