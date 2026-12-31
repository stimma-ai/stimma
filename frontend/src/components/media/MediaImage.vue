<template>
  <!--
    Media library image component.
    Wraps AppImage with media-specific functionality:
    - URL computation from mediaId/fileHash
    - Drag-drop as source (for in-app transfers)
    - Context menu integration (enabled by default when mediaId is provided)
  -->
  <AppImage
    class="[&_img]:[-webkit-touch-callout:none]"
    :src="imageSrc"
    :alt="alt"
    :contain="contain"
    :intrinsic-width="pixelWidth"
    :intrinsic-height="pixelHeight"
    :background-class="backgroundClass"
    :has-alpha="hasAlpha"
    :container-class="containerClass"
    :img-class="imgClass"
    :object-position="objectPosition"
    :loading="loading"
    :draggable="draggable"
    :data-touch-drag="mediaId && draggable !== false && draggable !== 'false' ? '' : undefined"
    :retry-on-error="thumbnail || isAudio"
    :queued="effectiveQueued"
    :preserve-previous-on-src-change="preservePreviousOnSrcChange"
    @click="$emit('click', $event)"
    @load="$emit('load', $event)"
    @error="$emit('error', $event)"
    @dragstart="handleDragStart"
    @dragend="onDragEnd"
    @contextmenu="handleContextMenu"
  >
    <slot />
  </AppImage>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import AppImage from './AppImage.vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { useDesktopDrag } from '../../composables/useDesktopDrag'
import { createDragPreview, handleDragEnd } from '../../composables/useDragPreview'
import { editorLivePreview } from '../../imageEditor/liveEditorPreview'

const contextMenu = useMediaContextMenu()
const { isDesktop, handleDragStart: desktopHandleDragStart } = useDesktopDrag()

interface Props {
  /** Media ID from database (use this OR fileHash) */
  mediaId?: number
  /** Stable Asset identity when this payload is an Asset projection. */
  assetId?: number
  /** File hash (use this OR mediaId) */
  fileHash?: string
  /** File path for native drag in Tauri (optional, improves drag-to-desktop) */
  filePath?: string
  /** Display thumbnail (true) or full file (false). Default: true */
  thumbnail?: boolean
  /** Thumbnail size hint (128, 256, etc). Only used when thumbnail=true */
  thumbnailSize?: number
  /** Thumbnail generation mode. Defaults to 'fit' when contain is true, otherwise 'crop'. */
  thumbnailMode?: 'crop' | 'fit'
  /** Alt text for image */
  alt?: string
  /** Use object-contain (fit whole image). Default is object-cover (fill, may crop). */
  contain?: boolean
  /** Matte shared by the letterbox, loading, and error states. */
  backgroundClass?: string
  /** Whether the source file has an alpha channel (media_items.has_alpha). Pass
   *  the media item's `has_alpha` field so the checkerboard only ever renders
   *  for genuinely transparent files. */
  hasAlpha?: boolean | null
  /** Additional classes for the container div */
  containerClass?: string
  /** Additional classes for the img element */
  imgClass?: string
  /**
   * CSS object-position for cover mode (e.g. a face focal point "50% 20%").
   * Pair with `thumbnailMode: 'fit'` so the full image is framed by the focal
   * point instead of the baked square crop. Defaults to centered.
   */
  objectPosition?: string
  /** Loading attribute for lazy loading */
  loading?: 'lazy' | 'eager'
  /** Whether the image is draggable. Default: true */
  draggable?: boolean | 'true' | 'false'
  /**
   * Enable built-in context menu. Default: true when mediaId is provided.
   * Set to false to handle contextmenu event yourself.
   */
  enableContextMenu?: boolean
  /** File format (e.g., 'png', 'mp4', 'stimmagrid.json') for drag compatibility */
  fileFormat?: string
  /** Whether this is a video file */
  isVideo?: boolean
  /** Whether this is an audio file. Audio has no renderable "full file", so we
   *  always show the waveform thumbnail (even in fit mode) instead of trying to
   *  load the raw audio into an <img> (which errors). */
  isAudio?: boolean
  /**
   * Route the load through the app-level thumbnail admission queue (bounded
   * concurrency, nearest-to-viewport first). Defaults to on for thumbnail
   * loads; full-file loads stay unqueued.
   */
  queued?: boolean
  /**
   * Delivery tier for a full (non-thumbnail) image load. 'screen' fetches the
   * 2560 px variant instead of the original when that is smaller; it needs
   * fileHash, fileFormat, pixelWidth, pixelHeight and fileSize to decide.
   * Drag-out, download and export keep using the original regardless.
   */
  tier?: 'original' | 'screen'
  /** Pixel width of the original (media_items.width), for tier selection. */
  pixelWidth?: number | null
  /** Pixel height of the original (media_items.height), for tier selection. */
  pixelHeight?: number | null
  /** Byte size of the original (media_items.file_size), for tier selection. */
  fileSize?: number | null
  /**
   * An exact image URL chosen by the caller (a progressive delivery tier).
   * Identity props still drive drag and the context menu.
   */
  src?: string
  /** Keep the shown picture until the next src has decoded (no blank frame). */
  preservePreviousOnSrcChange?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  thumbnail: true,
  alt: '',
  contain: false,
  containerClass: '',
  imgClass: '',
  loading: 'lazy',
  draggable: true,
  preservePreviousOnSrcChange: false,
  enableContextMenu: true  // Enabled by default - context menu fetches item info itself
})

const emit = defineEmits<{
  (e: 'click', event: MouseEvent): void
  (e: 'load', event: Event): void
  (e: 'error', event: Event): void
  (e: 'dragstart', event: DragEvent): void
  (e: 'contextmenu', payload: { event: MouseEvent; mediaId?: number; fileHash?: string }): void
}>()

const { getThumbnailUrl, getMediaFileUrl, getImageTierUrl } = useMediaApi()

// Thumbnail loads go through the admission queue unless explicitly opted out;
// full-file loads (fit mode heroes etc.) are never queued behind thumbnails.
const effectiveQueued = computed(() =>
  props.queued !== undefined ? props.queued : (props.thumbnail || props.isAudio === true)
)

// Compute image source URL
// Prefer fileHash for URLs (hash-based URLs are the standard, more cache-friendly)
// Fall back to mediaId if hash not provided
const imageSrc = computed(() => {
  const live = editorLivePreview(props.assetId)
  if (live) return live
  // An explicit src, even an empty one (the caller is still choosing), wins.
  if (props.src !== undefined) return props.src || undefined
  const identifier = props.fileHash ?? props.mediaId
  if (!identifier) return undefined

  // Audio: never load the raw file into an <img> — use the waveform thumbnail
  // regardless of fit/full mode (matches how the library renders audio).
  if (props.thumbnail || props.isAudio) {
    return getThumbnailUrl(identifier, props.thumbnailSize, { mode: props.thumbnailMode ?? (props.contain ? 'fit' : 'crop') })
  }
  if (props.tier === 'screen' && props.fileHash) {
    return getImageTierUrl({
      file_hash: props.fileHash,
      file_format: props.fileFormat,
      width: props.pixelWidth,
      height: props.pixelHeight,
      file_size: props.fileSize,
    }, 'screen')
  }
  return getMediaFileUrl(identifier)
})

async function handleDragStart(event: DragEvent) {
  if (!event.dataTransfer) return

  // Hold ⌥ (Option) to drag the real file out to Finder/desktop (native
  // Tauri drag). A plain drag is an in-app transfer (HTML5) that drop zones
  // can read via application/x-media-id. The two are mutually exclusive on
  // WKWebView, so the modifier picks the lane up front instead of trying to
  // do both on one gesture.
  if (isDesktop.value && event.altKey && props.mediaId && props.filePath) {
    await desktopHandleDragStart(event, props.mediaId, props.filePath)
    emit('dragstart', event)
    return
  }

  // Create a smaller drag preview image
  const identifier = props.mediaId ?? props.fileHash
  if (identifier) {
    const thumbnailUrl = editorLivePreview(props.assetId) ?? getThumbnailUrl(identifier, 128)
    createDragPreview(event, thumbnailUrl, props.mediaId, props.fileFormat, props.isVideo)
    if (props.assetId && props.mediaId) {
      event.dataTransfer.setData('application/x-stimma-assets', JSON.stringify({
        items: [{ asset_id: props.assetId, revision_id: null, media_id: props.mediaId }]
      }))
    }
  }

  // Also set file hash for in-app drag-drop
  if (props.fileHash) {
    event.dataTransfer.setData('application/x-file-hash', props.fileHash)
  }

  emit('dragstart', event)
}

function onDragEnd() {
  handleDragEnd()
}

function handleContextMenu(event: MouseEvent) {
  // If context menu is enabled and we have a mediaId, show the menu
  // The menu component fetches all needed item info (isVideo, isTrashed, etc.)
  if (props.enableContextMenu && props.mediaId) {
    contextMenu.show({
      event,
      mediaId: props.mediaId,
      assetId: props.assetId,
      fileHash: props.fileHash
    })
    return
  }

  // Otherwise emit event for parent to handle
  emit('contextmenu', {
    event,
    mediaId: props.mediaId,
    fileHash: props.fileHash
  })
}
</script>
