<template>
  <Teleport to="body">
    <div
      v-if="shown"
      class="pointer-events-none fixed z-menu overflow-hidden rounded-lg border border-edge-subtle bg-surface shadow-lg"
      :style="style"
      data-testid="production-peek"
    >
      <video :src="getMediaFileUrl(shown.take.media_id)" class="block w-full bg-matte" :style="{ aspectRatio: ratio }" autoplay muted loop playsinline />
      <div class="flex items-baseline gap-2 px-2.5 py-1.5 text-xs">
        <span class="min-w-0 flex-1 truncate text-content">{{ shown.take.label || 'Take' }}</span>
        <span v-if="shown.take.duration" class="flex-none font-mono tabular-nums text-content-tertiary">{{ formatSeconds(shown.take.duration) }}</span>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
// A take playing, large enough to tell it from the others, while the pointer
// rests on its small picture.
import { computed, onBeforeUnmount, shallowRef, watch } from 'vue'
import { useMediaApi } from '../composables/useMediaApi'
import { formatSeconds } from './timeline'
import { useEditor } from './useProductionEditor'

const editor = useEditor()
const { getMediaFileUrl } = useMediaApi()
const shown = shallowRef(editor.peek.value)
let timer: ReturnType<typeof setTimeout> | null = null
watch(editor.peek, next => {
  if (timer) clearTimeout(timer)
  // Moving on to the next take shows it at once.
  if (!next || shown.value) { shown.value = next; return }
  timer = setTimeout(() => { shown.value = next }, 220)
})
onBeforeUnmount(() => { if (timer) clearTimeout(timer) })

const ratio = computed(() => (shown.value?.take.width || 16) / (shown.value?.take.height || 9))
const style = computed(() => {
  const at = shown.value?.at
  if (!at) return {}
  const width = ratio.value >= 1 ? 320 : 200
  const left = Math.max(8, Math.min(window.innerWidth - width - 8, at.left + at.width / 2 - width / 2))
  const height = width / ratio.value + 30
  const above = at.top - height - 8
  return { width: `${width}px`, left: `${left}px`, top: `${above >= 8 ? above : Math.min(window.innerHeight - height - 8, at.bottom + 8)}px` }
})
</script>
