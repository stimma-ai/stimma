<template>
  <!-- The sheet's rating and Comment, at the end of the slideshow's bar. -->
  <template v-if="active">
    <template v-if="style === 'stars'">
      <SlideshowBarButton
        title="Rating"
        aria-haspopup="dialog"
        :compact="compact"
        :matte="matte"
        @click="ratingAnchor = ratingAnchor ? null : ($event.currentTarget as HTMLElement).getBoundingClientRect()"
      >
        <template v-if="review.stars">
          <span class="font-mono text-[12px] tabular-nums">{{ review.stars }}</span>
          <StarIcon class="-ml-0.5 h-4 w-4 text-amber-400" />
        </template>
        <StarOutlineIcon v-else class="h-icon-canvas w-icon-canvas" />
      </SlideshowBarButton>
      <SlideshowBarMenu :anchor="ratingAnchor" :compact="compact" title="Rating" @close="ratingAnchor = null">
        <div :class="compact ? 'flex justify-center pb-2' : ''">
          <SheetRate :sheet="sheet" :anchor="anchor" rating="stars" large />
        </div>
      </SlideshowBarMenu>
    </template>
    <template v-else-if="style === 'thumbs'">
      <SlideshowBarButton
        v-for="thumb in THUMBS"
        :key="thumb.value"
        :title="thumb.title"
        :aria-pressed="review.thumb === thumb.value"
        :on="thumb.value === 'up' && review.thumb === 'up'"
        :tone="thumb.value === 'down' && review.thumb === 'down' ? 'text-red-400' : ''"
        :compact="compact"
        :matte="matte"
        @click="sheet.setReview(anchor, { thumb: review.thumb === thumb.value ? null : thumb.value })"
      >
        <component :is="review.thumb === thumb.value ? thumb.solid : thumb.outline" class="h-icon-canvas w-icon-canvas" />
      </SlideshowBarButton>
    </template>
    <SlideshowBarButton
      :title="thread.length ? `${thread.length} ${thread.length === 1 ? 'comment' : 'comments'}` : 'Comment'"
      :compact="compact"
      :matte="matte"
      @click="openComments"
    >
      <ChatBubbleLeftIcon class="h-icon-canvas w-icon-canvas" />
      <span v-if="thread.length" class="-ml-0.5 font-mono text-[12px] tabular-nums">{{ thread.length }}</span>
    </SlideshowBarButton>
  </template>
</template>

<script setup lang="ts">
// A contact sheet's part of the app's slideshow: the rating every picture
// takes (stars in a picker, or thumbs) and its comments. The agent's own
// checks and labels stay on the sheet.
import { computed, ref, watch } from 'vue'
import { ChatBubbleLeftIcon, HandThumbDownIcon, HandThumbUpIcon, StarIcon as StarOutlineIcon } from '@heroicons/vue/24/outline'
import { HandThumbDownIcon as HandThumbDownSolid, HandThumbUpIcon as HandThumbUpSolid, StarIcon } from '@heroicons/vue/24/solid'
import SheetRate from './SheetRate.vue'
import SlideshowBarButton from '../SlideshowBarButton.vue'
import SlideshowBarMenu from '../SlideshowBarMenu.vue'
import { pictureAnchor, type SheetMediaEntry } from './sheetHtml'
import type { SheetContext } from './useContactSheet'

const props = defineProps<{
  sheet: SheetContext
  entry: SheetMediaEntry | null
  compact?: boolean
  matte?: boolean
}>()

const THUMBS = [
  { value: 'up' as const, title: 'Thumbs up', outline: HandThumbUpIcon, solid: HandThumbUpSolid },
  { value: 'down' as const, title: 'Thumbs down', outline: HandThumbDownIcon, solid: HandThumbDownSolid },
]

const active = computed(() => !!props.entry && !props.sheet.readonly.value)
const anchor = computed(() => pictureAnchor(props.sheet.root.value, props.entry))
const thread = computed(() => (anchor.value ? props.sheet.commentsFor(anchor.value) : []))
const style = computed(() => props.sheet.ratingStyle(anchor.value))
const review = computed(() => props.sheet.reviewOf(anchor.value))

// The picker closes once a rating is picked (or taken back), or the picture changes.
const ratingAnchor = ref<DOMRect | null>(null)
watch([anchor, () => review.value.stars], () => { ratingAnchor.value = null })

// The sheet's comment menu, hung from the bar: above it when the bar is low.
function openComments(event: MouseEvent) {
  if (!anchor.value) return
  const r = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const up = r.top > window.innerHeight / 2
  props.sheet.commentFor.value = { id: anchor.value, label: props.entry?.caption || 'this picture', x: r.right, y: up ? r.top - 6 : r.bottom + 6, up, mediaId: props.entry?.mediaId ?? null }
}
</script>
