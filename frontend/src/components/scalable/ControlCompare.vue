<template>
  <!-- Unsaved changes against the saved picture, on the wipe the editor
       uses for its own before and after. The host places this over the box
       its picture fills. -->
  <ImageCompareSlider
    v-if="active"
    :left-src="savedSrc"
    :right-src="previewSrc"
    left-label="Saved"
    right-label="Now"
    class="z-chrome"
    data-testid="controls-compare-wipe"
    @click.stop
    @close="stopControlsCompare(item)"
  />
</template>

<script setup>
import { computed, onBeforeUnmount, watch } from 'vue'
import ImageCompareSlider from '../ImageCompareSlider.vue'
import { controlsComparing, controlsPreviewUrl, stopControlsCompare } from '../../composables/useScalableControls'

const props = defineProps({
  item: { type: Object, default: null },
  // The saved picture, as the host is already showing it.
  savedSrc: { type: String, default: '' },
})

const previewSrc = computed(() => controlsPreviewUrl(props.item))
const active = computed(() => controlsComparing(props.item) && !!props.savedSrc && !!previewSrc.value)

// Escape leaves the comparison and nothing behind it.
function onKey(event) {
  if (event.key !== 'Escape') return
  event.stopPropagation()
  event.preventDefault()
  stopControlsCompare(props.item)
}
watch(active, (on) => {
  if (on) window.addEventListener('keydown', onKey, true)
  else window.removeEventListener('keydown', onKey, true)
}, { immediate: true })
onBeforeUnmount(() => window.removeEventListener('keydown', onKey, true))
</script>
