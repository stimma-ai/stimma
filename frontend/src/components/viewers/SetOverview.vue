<template>
  <div
    ref="containerRef"
    class="w-full h-full bg-slideshow-matt flex flex-col overflow-hidden"
  >
    <!-- Main content area with explicit scroll -->
    <div
      ref="scrollContainerRef"
      :class="inPanel ? 'p-3' : 'p-6 pt-20'"
      class="flex-1 overflow-auto min-h-0 custom-scrollbar"
    >
      <div v-if="loading" class="flex items-center justify-center h-full text-content-tertiary">
        Loading set...
      </div>

      <div v-else-if="error" class="flex items-center justify-center h-full text-red-500">
        {{ error }}
      </div>

      <div v-else-if="items.length === 0" class="flex items-center justify-center h-full text-content-tertiary">
        This set is empty
      </div>

      <div v-else class="flex flex-wrap gap-3 justify-center">
        <div
          v-for="(item, index) in items"
          :key="mediaIdOf(item.resolved) || index"
          class="group w-48 h-48 bg-base rounded overflow-hidden cursor-pointer transition-all relative hover:ring-2 hover:ring-selection/60"
          :draggable="!!item.resolved"
          :data-touch-drag="item.resolved ? '' : undefined"
          @click="selectItem(index, item)"
          @dragstart="handleItemDragStart($event, item.resolved)"
          @dragend="handleItemDragEnd"
        >
          <MediaImage
            v-if="item.resolved"
            :media-id="mediaIdOf(item.resolved)"
            :file-hash="item.resolved.file_hash"
            :file-path="item.resolved.file_path"
            :file-format="item.resolved.file_format"
            :alt="item.resolved.original_filename || 'Set item'"
            thumbnail
            :thumbnail-size="256"
            :draggable="false"
            container-class="w-full h-full"
            img-class="w-full h-full object-cover"
          />
          <div v-else class="w-full h-full flex items-center justify-center text-content-muted">
            <svg class="w-8 h-8" fill="none" viewBox="0 0 24 24" stroke-width="1" stroke="currentColor" data-stroke="own">
              <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m9-.75a9 9 0 11-18 0 9 9 0 0118 0zm-9 3.75h.008v.008H12v-.008z" />
            </svg>
          </div>
          <TileMarkerToggles v-if="item.resolved && mediaIdOf(item.resolved) != null" :media-id="mediaIdOf(item.resolved)" />
          <button
            v-if="item.resolved && !item.resolved.asset_id && !item.resolved.saved_asset_id"
            class="absolute right-2 top-2 z-10 flex h-7 w-7 items-center justify-center rounded-md bg-zinc-950/80 text-content-muted opacity-0 transition-all hover:text-content group-hover:opacity-100 disabled:opacity-100"
            :disabled="savingMediaIds.has(mediaIdOf(item.resolved))"
            title="Keep in All Assets"
            @click.stop="keepItem(item)"
          >
            <svg viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
              <path fill-rule="evenodd" d="M4.25 3A2.25 2.25 0 002 5.25v11.69c0 .839.968 1.306 1.624.782L10 12.62l6.376 5.102A1 1 0 0018 16.94V5.25A2.25 2.25 0 0015.75 3H4.25z" clip-rule="evenodd" />
            </svg>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted } from 'vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { createDragPreview, handleDragEnd } from '../../composables/useDragPreview'
import { MediaImage } from '../media'
import TileMarkerToggles from '../media/TileMarkerToggles.vue'
import { useMarkers } from '../../composables/useMarkers'
import axios from 'axios'
import { useOwnerProject } from '../../composables/useProjectScope'
import { useAssetApi } from '../../composables/useAssetApi'
import { addToast } from '../../composables/useToasts'

const props = defineProps({
  mediaId: {
    type: Number,
    required: true
  },
  // In the artifact panel there is no slideshow chrome to clear at the top.
  inPanel: {
    type: Boolean,
    default: false
  }
})

const emit = defineEmits(['select-item', 'loaded'])
const { loadMarkersForMedia } = useMarkers()

const { getThumbnailUrl } = useMediaApi()

const containerRef = ref(null)
const scrollContainerRef = ref(null)
const loading = ref(true)
const error = ref(null)
const title = ref('')
const description = ref('')
const items = ref([])
const savingMediaIds = ref(new Set())
const { promoteContextualMedia } = useAssetApi()
// Kept members land in the working project, like everything made inside it.
const keepProjectId = useOwnerProject()

async function keepItem(item) {
  const mediaId = mediaIdOf(item?.resolved)
  if (!mediaId || savingMediaIds.value.has(mediaId)) return
  savingMediaIds.value = new Set([...savingMediaIds.value, mediaId])
  try {
    const result = await promoteContextualMedia(mediaId, keepProjectId.value)
    item.resolved.saved_asset_id = result.asset.asset_id
    addToast('Kept in All Assets', 'success')
  } catch (error) {
    addToast(error?.response?.data?.detail || 'Could not keep member', 'error')
  } finally {
    const next = new Set(savingMediaIds.value)
    next.delete(mediaId)
    savingMediaIds.value = next
  }
}

async function loadContent() {
  loading.value = true
  error.value = null

  try {
    const response = await axios.get(`/api/media/${props.mediaId}/content`)
    const data = response.data

    title.value = data.title || ''
    description.value = data.description || ''
    items.value = data.items || []
    loadMarkersForMedia(items.value.map(item => mediaIdOf(item.resolved)).filter(id => id != null))

    emit('loaded', { title: title.value, description: description.value })
  } catch (e) {
    console.error('Failed to load set content:', e)
    error.value = 'Failed to load set content'
  } finally {
    loading.value = false
  }
}

function selectItem(index, item) {
  if (!item.resolved) return

  emit('select-item', {
    index,
    item,
    setData: {
      title: title.value,
      description: description.value,
      items: items.value
    }
  })
}

function mediaIdOf(media) {
  return media?.id ?? media?.media_id ?? undefined
}

function isVideoFormat(fileFormat) {
  return ['mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'].includes((fileFormat || '').toLowerCase())
}

function handleItemDragStart(event, media) {
  const mediaId = mediaIdOf(media)
  if (!mediaId || !media?.file_hash) return

  const thumbnailUrl = getThumbnailUrl(media.file_hash, 128)
  createDragPreview(event, thumbnailUrl, mediaId, media.file_format || '', isVideoFormat(media.file_format))
}

function handleItemDragEnd() {
  handleDragEnd()
}

onMounted(() => {
  loadContent()
})

watch(() => props.mediaId, () => {
  loadContent()
})
</script>
