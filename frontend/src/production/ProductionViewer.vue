<template>
  <div ref="wrapRef" class="relative flex min-h-0 min-w-0 items-center justify-center overflow-hidden bg-matte">
    <div
      ref="stageRef"
      class="rounded-media"
      :style="{ width: size.w + 'px', height: size.h + 'px' }"
      data-testid="production-viewer"
      @click="editor.togglePlayback()"
    />
    <div v-if="editor.state.loading && !editor.state.timeline" class="absolute inset-0 flex items-center justify-center">
      <Spinner size="lg" />
    </div>
  </div>
</template>

<script setup lang="ts">
// The picture at the video's own aspect, as large as the room allows.
import { onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import Spinner from '../components/ui/Spinner.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { Player } from './player'
import { textImageUrl } from './api'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const { getMediaFileUrl, getThumbnailUrl } = useMediaApi()
const wrapRef = ref<HTMLElement | null>(null)
const stageRef = ref<HTMLElement | null>(null)
const size = reactive({ w: 0, h: 0 })

function fit() {
  const el = wrapRef.value
  if (!el) return
  const doc = editor.state.timeline
  const ar = doc && doc.width > 0 && doc.height > 0 ? doc.width / doc.height : 16 / 9
  const w = Math.max(0, Math.min(el.clientWidth, el.clientHeight * ar))
  size.w = Math.floor(w)
  size.h = Math.floor(w / ar)
}

let observer: ResizeObserver | null = null
let shown = -1
onMounted(() => {
  const p = new Player(stageRef.value!, {
    file: (id: number) => getMediaFileUrl(id),
    poster: (id: number) => getThumbnailUrl(id, 512, { mode: 'fit' }),
    text: textImageUrl,
  }, {
    onTime: (t) => {
      if (Math.abs(t - shown) > 0.004) { shown = t; editor.state.t = t }
    },
    onState: (playing) => { editor.state.playing = playing },
  })
  p.muted = editor.state.muted
  editor.player.value = p
  if (editor.state.timeline) p.setTimeline(editor.state.timeline)
  if (typeof ResizeObserver !== 'undefined' && wrapRef.value) {
    observer = new ResizeObserver(fit)
    observer.observe(wrapRef.value)
  }
  fit()
})
onBeforeUnmount(() => observer?.disconnect())
watch(() => [editor.state.timeline?.width, editor.state.timeline?.height], fit)
</script>
