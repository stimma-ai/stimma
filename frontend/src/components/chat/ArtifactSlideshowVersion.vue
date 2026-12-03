<template>
  <!-- The version on screen, as the panel's own picker shows it: "v2 ⌄". -->
  <template v-if="current">
    <SlideshowBarButton
      :title="`Version ${current.revision.revision_number} of ${versions.length}`"
      aria-haspopup="dialog"
      :on="current.revision.id !== latestRevisionId"
      :compact="compact"
      :matte="matte"
      @click="menuAnchor = menuAnchor ? null : ($event.currentTarget as HTMLElement).getBoundingClientRect()"
    >
      <span class="font-mono text-[12px] tabular-nums">v{{ current.revision.revision_number }}</span>
      <Caret class="-ml-0.5 opacity-70" />
    </SlideshowBarButton>
    <SlideshowBarMenu :anchor="menuAnchor" :compact="compact" title="Versions" @close="menuAnchor = null">
      <div class="max-h-72 overflow-y-auto custom-scrollbar" :class="compact ? '' : 'w-60'">
        <button
          v-for="version in versions"
          :key="version.revision.id"
          type="button"
          class="flex w-full items-center gap-2 rounded-md px-3 py-2 text-left text-xs text-content transition-colors hover:bg-overlay-subtle"
          :class="[version.revision.id === current.revision.id ? 'bg-overlay-subtle' : '', compact ? 'min-h-11 text-[13px]' : '']"
          @click="pick(version.index)"
        >
          <span class="w-6 flex-shrink-0 font-semibold">v{{ version.revision.revision_number }}</span>
          <span class="min-w-0 flex-1 truncate text-content-muted">{{ version.revision.note || '—' }}</span>
          <span v-if="version.revision.id === latestRevisionId" class="flex-shrink-0 text-[10px] text-content-tertiary">latest</span>
        </button>
      </div>
    </SlideshowBarMenu>
  </template>
</template>

<script setup lang="ts">
// The artifact panel's part of the app's slideshow, which walks the asset's
// versions: the one on screen and a menu of the others, newest first.
import { computed, ref, watch } from 'vue'
import Caret from '../ui/Caret.vue'
import SlideshowBarButton from '../SlideshowBarButton.vue'
import SlideshowBarMenu from '../SlideshowBarMenu.vue'
import type { ArtifactRevision } from '../../composables/useArtifactStage'

const props = defineProps<{
  /** The slideshow's entries, oldest version first. */
  entries: Array<{ key: string; revisionId: number | null }>
  revisions: ArtifactRevision[]
  latestRevisionId: number | null
  item: { _slideshowItemKey?: string } | null
  goTo: (index: number) => void
  compact?: boolean
  matte?: boolean
}>()

const versions = computed(() => props.entries
  .map((entry, index) => ({ index, revision: props.revisions.find(rev => rev.id === entry.revisionId) }))
  .filter((version): version is { index: number; revision: ArtifactRevision } => !!version.revision)
  .reverse())
const current = computed(() => {
  const index = props.entries.findIndex(entry => entry.key === props.item?._slideshowItemKey)
  return versions.value.find(version => version.index === index) ?? null
})

const menuAnchor = ref<DOMRect | null>(null)
watch(() => props.item?._slideshowItemKey, () => { menuAnchor.value = null })
function pick(index: number) {
  menuAnchor.value = null
  props.goTo(index)
}
</script>
