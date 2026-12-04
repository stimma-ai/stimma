<template>
  <Teleport to="body">
    <template v-if="rect">
      <!-- Glow ring over the target. An overlay div rather than classes on the
           target, so the target never knows it is being pointed at. The
           multi-layer glow needs a composed box-shadow, which Tailwind can't
           express; inline style is the exception here. -->
      <div
        class="pointer-events-none fixed z-top rounded-lg transition-all duration-200"
        :style="{
          left: `${rect.left - 3}px`,
          top: `${rect.top - 3}px`,
          width: `${rect.width + 6}px`,
          height: `${rect.height + 6}px`,
          boxShadow: '0 0 0 1.5px rgba(59,130,246,0.9), 0 0 0 5px rgba(59,130,246,0.18), 0 0 24px 2px rgba(59,130,246,0.25)',
          background: 'rgba(59,130,246,0.08)',
        }"
      />
      <!-- Bubble, to the right of the target -->
      <div
        ref="bubbleEl"
        v-bind="$attrs"
        class="fixed z-top rounded-lg border border-edge bg-surface-raised px-4 pb-3 pt-3.5 shadow-[0_12px_32px_rgba(0,0,0,0.55),0_2px_8px_rgba(0,0,0,0.4)]"
        :style="{ left: `${bubble.left}px`, top: `${bubble.top}px`, width: `${width}px` }"
      >
        <div class="absolute -left-[6px] h-2.5 w-2.5 rotate-45 border-b border-l border-edge bg-surface-raised" :style="{ top: `${bubble.arrowTop}px` }" />
        <slot />
      </div>
    </template>
  </Teleport>
</template>

<script setup lang="ts">
/**
 * A coach mark: a glow ring on one element and a bubble beside it. Used by
 * the first-run tour and the coach mark after setup. The bubble's content is
 * the slot; this only places it, and follows the target as the layout moves.
 */
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

defineOptions({ inheritAttrs: false })

const props = withDefaults(defineProps<{
  /** The element pointed at; nothing shows without it. */
  target: Element | null
  width?: number
  /** Changes when the content does, so the bubble is measured again. */
  contentKey?: unknown
}>(), { width: 272, contentKey: null })
const emit = defineEmits<{ lost: [] }>()

const rect = ref<{ left: number; top: number; width: number; height: number } | null>(null)
const bubbleEl = ref<HTMLElement | null>(null)
const bubble = ref({ left: 0, top: 0, arrowTop: 20 })

function reposition() {
  const el = props.target
  if (!el || !el.isConnected) {
    if (rect.value) emit('lost')
    rect.value = null
    return
  }
  const r = el.getBoundingClientRect()
  rect.value = { left: r.left, top: r.top, width: r.width, height: r.height }
  const height = bubbleEl.value?.offsetHeight ?? 150
  const desiredTop = r.top + r.height / 2 - 30
  const top = Math.max(12, Math.min(desiredTop, window.innerHeight - height - 12))
  bubble.value = { left: r.right + 14, top, arrowTop: r.top + r.height / 2 - top - 5 }
}

async function measure() {
  await nextTick()
  reposition()
  // The first pass may run before the bubble exists (its height estimated);
  // measure again now that it's in the DOM so the bottom-edge clamp is exact.
  await nextTick()
  reposition()
}

watch(() => [props.target, props.contentKey], measure, { immediate: true })

onMounted(() => {
  window.addEventListener('resize', reposition)
  document.addEventListener('scroll', reposition, true)
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', reposition)
  document.removeEventListener('scroll', reposition, true)
})

defineExpose({ bubbleEl })
</script>
