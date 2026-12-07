<template>
  <!-- Sits in the picture's box, so it also says how large that box is. -->
  <span ref="probe" class="hidden"></span>
  <!-- A render that takes long enough to notice: a line across the top of the
       picture that fills over the time the last one took, and a quiet mark in
       the corner. Quick renders show neither. -->
  <div
    v-if="job"
    class="pointer-events-none absolute inset-x-0 top-0 z-chrome h-0.5 overflow-hidden transition-opacity duration-200"
    :class="armed ? 'opacity-100 delay-300' : 'opacity-0'"
    role="progressbar"
    aria-label="Rendering"
    data-testid="controls-render-bar"
  >
    <div
      class="h-full rounded-r-full bg-accent-hi"
      :class="job.expectedMs ? '' : 'w-full animate-pulse'"
      :style="job.expectedMs ? { width: armed ? '94%' : '0%', transition: armed ? `width ${job.expectedMs}ms cubic-bezier(0.3, 0.6, 0.4, 1)` : 'none' } : null"
    ></div>
  </div>
  <!-- The same quiet mark the slideshow shows while a sharper picture loads. -->
  <div
    v-if="job"
    class="pointer-events-none absolute bottom-3 right-3 z-chrome rounded-full bg-black/55 p-1.5 backdrop-blur transition-opacity duration-200"
    :class="armed ? 'opacity-100 delay-300' : 'opacity-0'"
    aria-hidden="true"
  >
    <Spinner size="sm" />
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Spinner from '../ui/Spinner.vue'
import { controlsRenderJob, setControlsBox } from '../../composables/useScalableControls'

const props = defineProps({
  item: { type: Object, default: null },
})

const job = computed(() => controlsRenderJob(props.item))
const armed = ref(false)
watch(() => job.value?.id, async (id) => {
  armed.value = false
  if (id == null) return
  await nextTick()
  requestAnimationFrame(() => { armed.value = job.value?.id === id })
}, { immediate: true })

// The sharp preview is rendered at the size the picture is drawn.
const probe = ref(null)
let observer = null
function measure() {
  const box = probe.value?.parentElement?.getBoundingClientRect()
  if (box) setControlsBox(props.item, Math.max(box.width, box.height) * (window.devicePixelRatio || 1))
}
onMounted(() => {
  measure()
  if (!probe.value?.parentElement) return
  observer = new ResizeObserver(measure)
  observer.observe(probe.value.parentElement)
})
watch(() => props.item?.asset_id ?? props.item?.id, measure)
onBeforeUnmount(() => observer?.disconnect())
</script>
