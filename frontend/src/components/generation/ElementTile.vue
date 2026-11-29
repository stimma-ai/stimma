<template>
  <!-- One of an element's images: square, centered; the library grid's checkbox and
       selection ring; one caption line (the short caption; the full title and who picked
       it on hover). The check is the only control: click, Space or Enter. Right-click or a
       long press opens the image larger, in the slideshow. -->
  <div class="min-w-0" data-element-ref-tile-wrap>
    <div
      class="relative aspect-square bg-matte overflow-hidden rounded-media cursor-pointer select-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
      :class="checked ? 'ring-2 ring-selection ring-inset' : ''"
      :title="hint"
      role="checkbox"
      tabindex="0"
      :aria-checked="checked"
      :aria-label="title || caption"
      data-element-ref-tile
      :data-member-key="memberKey"
      @click="onClick"
      @keydown.space.prevent="$emit('toggle')"
      @keydown.enter.prevent="$emit('toggle')"
      @contextmenu.prevent="$emit('view')"
      @pointerdown="onPointerDown"
      @pointerup="cancelPress"
      @pointerleave="cancelPress"
      @pointercancel="cancelPress"
    >
      <MediaImage
        :media-id="mediaId"
        :thumbnail="true"
        :thumbnail-size="256"
        :draggable="false"
        :enable-context-menu="false"
        container-class="w-full h-full"
        class="w-full h-full object-cover transition-opacity"
        :class="checked ? '' : 'opacity-35'"
      />
      <!-- The library grid's checkbox (VirtualMediaGrid). Checked: solid selection, white mark. -->
      <div class="absolute top-1.5 left-1.5 z-10 pointer-events-none">
        <div
          class="w-5 h-5 border-2 rounded-md flex items-center justify-center"
          :class="checked ? 'bg-selection border-selection' : 'bg-black/55 backdrop-blur-md border-edge-strong'"
        >
          <svg v-if="checked" class="w-4 h-4 text-white" fill="none" viewBox="0 0 24 24" stroke-width="3" stroke="currentColor" data-stroke="own">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12.75l6 6 9-13.5" />
          </svg>
        </div>
      </div>
    </div>
    <p class="mt-1 truncate text-[11px] leading-[14px] text-content-secondary" :title="title">{{ caption }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import MediaImage from '../media/MediaImage.vue'

const props = defineProps<{
  memberKey: string
  mediaId: number
  /** The image's full title. */
  title: string
  /** What the tile shows: the part of the title that tells it apart from its siblings. */
  caption: string
  checked: boolean
  pickedBy?: 'you' | 'prompt' | null
}>()
const emit = defineEmits<{ toggle: []; view: [] }>()

const hint = computed(() => {
  const by = props.pickedBy === 'you' ? 'Picked by you' : props.pickedBy === 'prompt' ? 'Picked for this prompt' : ''
  return [props.title, by].filter(Boolean).join('\n')
})

// A long press (touch) opens the image larger instead of checking it.
let pressTimer: ReturnType<typeof setTimeout> | null = null
let pressed = false
function onPointerDown(e: PointerEvent) {
  pressed = false
  if (e.pointerType !== 'touch') return
  pressTimer = setTimeout(() => { pressed = true; emit('view') }, 500)
}
function cancelPress() { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null } }
function onClick() {
  cancelPress()
  if (pressed) { pressed = false; return }
  emit('toggle')
}
</script>
