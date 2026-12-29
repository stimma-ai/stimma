<template>
  <!-- Focus anywhere in the panel gives it the keys: ←/→ step versions, Space
       plays and pauses a video, Enter opens the slideshow, Escape closes. -->
  <div ref="rootRef" tabindex="-1" class="flex-1 min-w-0 bg-matte flex flex-col relative overflow-hidden outline-none" data-testid="artifact-stage" @keydown="onKeydown">
    <!-- Header -->
    <div v-if="!isEmpty" class="flex flex-wrap items-center gap-2.5 px-3.5 py-2 border-b border-edge-subtle bg-surface/60 flex-shrink-0">
      <div v-if="!workspaceArchive" class="min-w-0" :draggable="!!workspaceFile" @dragstart="workspaceFile && chatId != null && dragWorkspaceFile($event, chatId, workspaceFile)">
        <VideoTitle ref="videoTitleRef" v-if="isVideoNamed && !workspaceFile" :asset-id="asset!.id" :title="asset?.title" />
        <div v-else class="text-[12.5px] font-semibold text-content truncate">{{ workspaceFile?.name || asset?.title || 'Untitled' }}</div>
        <div class="text-[10.5px] text-content-muted">
          <span v-if="workspaceFile" class="font-mono">{{ workspaceFile.path }} · {{ fileSize(workspaceFile.size) }}</span>
          <ElementKindLine v-else-if="heroKind === 'element' && viewedRevision" :media-id="viewedRevision.media_id" />
          <template v-else>{{ kindLabel }}<template v-if="revisions.length"> · {{ versionSubline }}</template></template>
        </div>
      </div>
      <StageMarkers v-if="!workspaceFile && viewedRevision?.media_id != null" :media-id="viewedRevision.media_id" :narrow="narrow" />

      <div class="ml-auto flex flex-wrap items-center justify-end gap-0.5 min-w-0" :class="workspaceArchive ? 'w-full' : ''">
        <!-- The kebab is the same menu the artwork's right-click gives, anchored
             under the button. A second, smaller menu of its own would just be a
             place for actions to go missing. -->
        <div ref="fileControlsRef" class="flex items-center min-w-0" :class="workspaceArchive ? 'flex-1' : ''" />
        <template v-if="workspaceFile && !workspaceArchive">
          <FileActions :file="workspaceFile" :url="fileUrl(chatId!, workspaceFile, 'content', true)" @attach="$emit('attach-file', workspaceFile)" @save="$emit('save-file', workspaceFile)" />
        </template>
        <template v-else-if="!workspaceFile && !isEmpty">
          <!-- Package exports stay one click away. -->
          <button
            v-if="heroKind === 'package'"
            type="button"
            class="inline-flex items-center gap-2 h-7 pl-2 pr-2.5 mr-1 rounded-md bg-overlay-subtle hover:bg-overlay-medium text-xs text-content transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
            title="Download ZIP"
            :disabled="downloadingPackage"
            @click="downloadPackage('zip')"
          >
            <ArchiveBoxIcon class="w-4 h-4 text-accent" />
            <span class="font-medium">Download ZIP</span>
          </button>
          <button
            v-if="heroKind === 'package'"
            type="button"
            class="inline-flex items-center gap-2 h-7 px-2.5 mr-1 rounded-md bg-overlay-subtle hover:bg-overlay-medium text-xs text-content transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
            :disabled="downloadingPackage"
            @click="downloadPackage('pdf')"
            title="Download PDF"
          >
            <DocumentArrowDownIcon class="w-4 h-4 text-accent" />
            <span class="font-medium">Download PDF</span>
          </button>
          <button
            v-if="viewedRevision && !onNewest && heroKind !== 'sheet'"
            type="button"
            class="flex items-center gap-1 h-7 px-2 rounded-md text-[11px] font-medium text-accent hover:bg-overlay-subtle transition-colors"
            @click="$emit('jump-newest')"
          >
            <ArrowUpIcon class="w-3.5 h-3.5" />
            Jump to newest
          </button>
          <div v-if="production" ref="productionActions" class="flex" />
          <Button v-else-if="canEditVideo" variant="primary" size="sm" class="mr-1.5" data-testid="production-edit" @click="startEditingVideo">Edit</Button>
          <!-- Version dropdown. Trigger-ghost per §7: no border, no fill; the
               off-latest state earns the accent because it is a real state, not
               decoration. -->
          <div v-if="!workspaceFile && !isEmpty" class="relative" ref="versionMenuRef">
            <button
              type="button"
              class="flex items-center gap-1 h-7 px-2 rounded-md text-[11px] font-medium transition-colors hover:bg-overlay-subtle disabled:opacity-50"
              :class="onNewest ? 'text-content-secondary hover:text-content' : 'text-accent'"
              :disabled="!revisions.length"
              @click="showVersionMenu = !showVersionMenu"
            >
              v{{ viewedRevision?.revision_number ?? '—' }}
              <ChevronDownIcon class="w-3 h-3" />
            </button>
            <div
              v-if="showVersionMenu"
              class="absolute right-0 mt-1 w-60 max-h-72 overflow-y-auto bg-surface border border-edge-subtle rounded-lg shadow-lg z-menu py-1 custom-scrollbar"
            >
              <button
                v-for="rev in reversedRevisions"
                :key="rev.id"
                type="button"
                class="w-full flex items-center gap-2 px-3 py-2 text-left text-xs transition-colors"
                :class="rev.id === viewedRevisionId ? 'text-content bg-overlay-subtle' : 'text-content hover:bg-overlay-subtle'"
                @click="selectVersion(rev.id)"
              >
                <span class="font-semibold w-6 flex-shrink-0">v{{ rev.revision_number }}</span>
                <span class="flex-1 min-w-0 truncate text-content-muted">{{ rev.note || '—' }}</span>
                <span v-if="rev.id === latestRevisionId" class="text-[10px] text-content-tertiary flex-shrink-0">latest</span>
              </button>
            </div>
          </div>

          <button
            v-if="!workspaceFile && !isEmpty && !onNewest"
            type="button"
            class="h-7 px-2 rounded-md text-[11px] font-medium text-content-secondary hover:text-content hover:bg-overlay-subtle transition-colors disabled:opacity-50"
            :disabled="loading"
            @click="$emit('set-latest')"
          >
            {{ loading ? 'Setting…' : 'Set as latest' }}
          </button>
          <!-- A print's own controls, by the picture. -->
          <button
            v-if="hasControls"
            type="button"
            class="flex h-7 items-center gap-1.5 rounded-md px-2 text-[11px] font-medium transition-colors coarse:h-11 coarse:px-3"
            :class="showControls ? 'bg-overlay-light text-content' : 'text-content-secondary hover:bg-overlay-subtle hover:text-content'"
            :aria-pressed="showControls"
            data-testid="stage-controls-toggle"
            @click="showControls = !showControls"
          >
            <AdjustmentsHorizontalIcon class="h-4 w-4" />
            Controls
            <span v-if="stageControls.dirty.value && !showControls" class="h-1.5 w-1.5 rounded-full bg-accent-hi"></span>
          </button>
          <IconButton v-if="canOpenSlideshow && !heroOpensSlideshow" title="Open slideshow" aria-label="Open slideshow" @click="openSlideshow"><ArrowsPointingOutIcon class="w-4 h-4" /></IconButton>
          <IconButton v-if="heroKind !== 'package' && heroKind !== 'sheet' && heroKind !== 'element'" title="Download" aria-label="Download" @click="downloadRevision"><ArrowDownTrayIcon class="w-4 h-4" /></IconButton>
          <div ref="overflowButtonRef" class="flex">
            <IconButton title="Actions" @click="onOverflowClick">
              <EllipsisHorizontalIcon class="w-4 h-4" />
            </IconButton>
          </div>
        </template>
      </div>
    </div>

    <div ref="bodyRef" class="flex min-h-0 flex-1" :class="controlsPlace.beside ? '' : 'flex-col'">
    <!-- Hero -->
    <div class="flex-1 min-h-0 min-w-0 flex flex-col relative" :class="workspaceFile || heroKind === 'sheet' || heroKind === 'element' ? '' : 'px-3 pt-3'">
      <FileViewer v-if="workspaceFile && chatId != null && active !== false" :controls-target="fileControlsRef" :key="fileUrl(chatId, workspaceFile)" :url="fileUrl(chatId, workspaceFile)" :name="workspaceFile.name" :mime="workspaceFile.mime" :size="workspaceFile.size" :workspace-file="workspaceFile" :chat-id="chatId" class="flex-1 min-h-0" @attach="$emit('attach-file', $event)" @save="$emit('save-file', $event)" />
      <div v-else-if="loading && !viewedRevision" class="flex-1 flex items-center justify-center text-content-muted text-sm">
        Loading…
      </div>
      <div v-else-if="isEmpty" class="flex-1 flex flex-col items-center justify-center gap-1.5 text-center px-8">
        <div class="text-sm text-content-secondary">Nothing selected</div>
        <div class="text-xs text-content-muted max-w-xs leading-relaxed">Click a file or version in the conversation to view it here.</div>
      </div>
      <div v-else-if="!viewedRevision" class="flex-1 flex items-center justify-center text-content-muted text-sm">
        No versions yet
      </div>
      <template v-else>
        <!-- A contact sheet is a page you read and review, not a picture. -->
        <!-- An element is read like a document: cover, instructions, what it holds. -->
        <ElementPanelViewer
          v-if="heroKind === 'element'"
          :key="'element-' + viewedRevision.media_id"
          :media-id="viewedRevision.media_id"
          class="flex-1 min-h-0"
          @open-media="(ids, index) => $emit('open-members', ids, index)"
        />
        <!-- Keyed by the sheet, not the version: a new version loads in place
             and the visit (what's marked new, where you are) carries on. -->
        <ContactSheetViewer
          v-else-if="heroKind === 'sheet'"
          :key="'sheet-' + (asset?.id ?? viewedRevision.media_id)"
          :media-id="viewedRevision.media_id"
          :chat-id="chatId ?? null"
          class="flex-1 min-h-0"
        />
        <!-- A set or grid is worked in place: its tiles take markers, and a
             click on one opens the slideshow over the members. -->
        <SetOverview
          v-else-if="heroKind === 'set'"
          :key="'set-' + viewedRevision.media_id"
          :media-id="viewedRevision.media_id"
          in-panel
          class="flex-1 min-h-0 !bg-transparent"
          @select-item="onSetItemSelect"
        />
        <GridViewer
          v-else-if="heroKind === 'grid'"
          :key="'grid-' + viewedRevision.media_id"
          :media-id="viewedRevision.media_id"
          in-panel
          class="flex-1 min-h-0 !bg-transparent"
          @select-cell="onGridCellSelect"
        />
        <ProductionStage v-else-if="production && active !== false" ref="productionRef" :key="'production-' + productionKey" :media-id="viewedRevision.media_id" :asset-id="asset?.id ?? null" :chat-id="chatId ?? null" :title="asset?.title" :actions-target="productionActions" :agent-working="agentWorking" @chat="$emit('close')" @saved="$emit('controls-saved', $event)" @refer="$emit('refer-item', $event)" />
        <div
          v-else
          class="relative flex-1 min-h-0 rounded-media overflow-hidden"
          :class="heroOpensSlideshow ? 'cursor-zoom-in' : ''"
          @click="onHeroClick"
          @contextmenu="onHeroContextMenu"
        >
          <LayoutViewer v-if="heroKind === 'layout'" :media-id="viewedRevision.media_id" class="w-full h-full" @document-keydown="onKeydown" @document-contextmenu="onHeroContextMenu" />
          <SvgViewer v-else-if="heroKind === 'vector'" :media-id="viewedRevision.media_id" class="w-full h-full" />
          <SpritePlayer v-else-if="heroKind === 'sprite'" :key="viewedRevision.media_id" :media-id="viewedRevision.media_id" class="w-full h-full" />
          <PackageViewer v-else-if="heroKind === 'package'" :key="viewedRevision.media_id" :media-id="viewedRevision.media_id" class="w-full h-full" @escape="onKeydown" @key="onKeydown" @frame-contextmenu="onHeroContextMenu" />
          <!-- Video hero: the slideshow's player. MseLoopPlayback presents
               repeated A/V fragments on one forward-moving timeline, so loops
               never seek; the controller owns src, so none is bound here. -->
          <template v-else-if="heroKind === 'video' && active !== false">
            <video
              ref="videoRef"
              :key="viewedRevision.media_id"
              :poster="getThumbnailUrl(viewedRevision.media_id, 1024, { mode: 'fit' })"
              muted
              class="w-full h-full object-contain"
              playsinline
              @timeupdate="onVideoTime"
            />
            <VideoTransportBar
              :transport="videoTransport"
              @click.stop
              class="absolute left-1/2 -translate-x-1/2 bottom-6 w-[620px] max-w-[75%] z-10 bg-black/40 backdrop-blur-xl border border-white/10 rounded-lg px-3 py-1.5 shadow-[0_4px_20px_rgba(0,0,0,0.3)] cursor-default"
            >
              <!-- The panel's video is an ambient loop, like the chat's media
                   strip: sound is one pass from the top, then quiet again. -->
              <VideoAuditionControl
                v-if="hasAudio !== false"
                quiet
                class="flex-shrink-0"
                :active="auditionActive"
                :progress="auditionProgress"
                @toggle="toggleAudition"
              />
            </VideoTransportBar>
          </template>
          <MediaImage
            v-else-if="fileKind(viewedRevision.file_format) === 'image'"
            :media-id="viewedRevision.media_id"
            :file-hash="heroImage?.file_hash"
            :src="controlsPreview || heroSrc || undefined"
            preserve-previous-on-src-change
            :thumbnail="false"
            :contain="false"
            :enable-context-menu="false"
            container-class="w-full h-full !bg-transparent"
            img-class="!object-contain !bg-none !bg-transparent"
            alt="Artifact"
          />
          <FileViewer v-else-if="active !== false" :controls-target="fileControlsRef" :url="getMediaFileUrl(viewedRevision.media_id)" :name="viewedRevision.filename || 'artifact.' + viewedRevision.file_format" :mime="viewedRevision.mime" :size="viewedRevision.file_size" :media-id="viewedRevision.media_id" :workspace-file="artifactFile" :chat-id="chatId" class="w-full h-full" @attach="$emit('attach-file', $event)" @save="$emit('save-file', $event)" />
          <!-- Unsaved control changes: a slow render's progress, and the wipe
               against the saved picture. -->
          <ControlRenderBar v-if="hasControls" :item="controlsItem" />
          <ControlCompare v-if="hasControls" :item="controlsItem" :saved-src="heroSrc || ''" />
        </div>

        <!-- Chip bar beneath the hero. The vector viewer reports the document's
             own size in its control row, so this would just say it twice. -->
        <div v-if="showDimensionChip && !production" class="flex-none flex items-center gap-1.5 py-2">
          <div class="h-7 flex items-center px-2.5 bg-black/55 backdrop-blur-sm rounded text-[11px] font-mono text-white/80">
            {{ viewedRevision.width }} × {{ viewedRevision.height }}
          </div>
          <span class="flex-1"></span>
        </div>
      </template>
    </div>
    <!-- The controls go where the picture has room to spare: beside a
         picture that leaves the panel's width free, under one that leaves its
         height. -->
    <div
      v-if="hasControls && showControls"
      class="flex-shrink-0 overflow-y-auto bg-surface px-3 py-3 custom-scrollbar"
      :class="controlsPlace.beside ? 'w-72 border-l border-edge-subtle' : 'border-t border-edge-subtle'"
      :style="controlsPlace.beside ? null : { maxHeight: controlsPlace.deck + 'px' }"
      :data-placement="controlsPlace.beside ? 'beside' : 'below'"
      data-testid="stage-controls"
    >
      <ScalableControls :item="controlsItem" :columns="controlsPlace.columns" :chat-id="chatId ?? null" pin-save @saved="$emit('controls-saved', $event)" />
    </div>
    </div>
    <!-- A print downloads the way the viewer exports it: at a size you pick. -->
    <ExportModal
      :show="!!exportItem"
      :media-ids="exportItem ? [exportItem.id] : []"
      :media-items="exportItem ? [exportItem] : []"
      @close="exportItem = null"
    />
  </div>
</template>

<script setup lang="ts">
import FileActions from './FileActions.vue'
import ElementPanelViewer from '../elements/ElementPanelViewer.vue'
import ElementKindLine from '../elements/ElementKindLine.vue'
import FileViewer from '../viewers/FileViewer.vue'
import Button from '../ui/Button.vue'
import { fileUrl, fileSize, dragWorkspaceFile, fileKind, type WorkspaceFile } from '../../utils/fileRefs'
import { computed, reactive, ref, watch, onBeforeUnmount, onMounted, onActivated, onDeactivated } from 'vue'
import {
  ChevronDownIcon,
  EllipsisHorizontalIcon,
  ArrowUpIcon,
  ArchiveBoxIcon,
  DocumentArrowDownIcon,
  ArrowDownTrayIcon,
  ArrowsPointingOutIcon,
  AdjustmentsHorizontalIcon,
} from '@heroicons/vue/24/outline'
import { consumeEscape, hasEscapeLayer } from '../../utils/escapeLayers'
import axios from 'axios'
import { getApiBase } from '../../apiConfig'
import { addToast } from '../../composables/useToasts'
import { useDesktopDownload } from '../../composables/useDesktopDownload'
import { MediaImage } from '../media'
import IconButton from '../ui/IconButton.vue'
import ScalableControls from '../scalable/ScalableControls.vue'
import ExportModal from '../ExportModal.vue'
import { isScalableImage } from '../../utils/scalableImage'
import { controlsPreviewUrl, useScalableControls } from '../../composables/useScalableControls'
import ControlCompare from '../scalable/ControlCompare.vue'
import ControlRenderBar from '../scalable/ControlRenderBar.vue'
import LayoutViewer from '../viewers/LayoutViewer.vue'
import SvgViewer from '../viewers/SvgViewer.vue'
import SpritePlayer from '../viewers/SpritePlayer.vue'
import PackageViewer from '../viewers/PackageViewer.vue'
import ContactSheetViewer from '../sheets/ContactSheetViewer.vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { useMediaContextMenu } from '../../composables/useMediaContextMenu'
import { getMediaType } from '../../utils/mediaTypes'
import { useProgressiveImage } from '../../composables/useImageDelivery'
import { preloadAndDecodeImage, isDecodedImageReady, decodedImageEvictionGeneration } from '../../utils/decodedImageCache'
import { isTieredImage, tierServesOriginal } from '../../utils/imageTiers'
import { nearbyPreloadIndices } from '../../utils/slideshowPreload'
import type { ArtifactRevision } from '../../composables/useArtifactStage'
import { toProjectId } from '../../utils/projectScope'
import VideoTransportBar from '../media/VideoTransportBar.vue'
import VideoAuditionControl from '../viewers/VideoAuditionControl.vue'
import SetOverview from '../viewers/SetOverview.vue'
import GridViewer from '../viewers/GridViewer.vue'
import StageMarkers from './StageMarkers.vue'
import { useVideoTransport } from '../../composables/useVideoTransport'
import { useMediaPlayback, useManagedMediaElement } from '../../composables/useMediaPlayback'
import { mobileAutoplayAllowed } from '../../composables/useMobilePlaybackLifecycle'
import { MseLoopPlayback } from '../../utils/mseLoopPlayback'
import { useLightDismiss } from '../../composables/useLightDismiss'
import ProductionStage from '../../production/ProductionStage.vue'
import VideoTitle from '../../production/VideoTitle.vue'
import { useProductionHero } from '../../production/stageSeam'

const props = defineProps<{
  active?: boolean
  /** The agent is at work in this chat. */
  agentWorking?: boolean
  workspaceFile?: WorkspaceFile | null
  chatId?: number | string
  // The chat's project; the media menu acts in it. Looked up from the chat
  // when the host doesn't pass it.
  projectId?: number | null
  asset: { id: number; title: string | null; current_revision_id: number } | null
  revisions: ArtifactRevision[]
  viewedRevisionId: number | null
  viewedRevision: ArtifactRevision | null
  latestRevisionId: number | null
  onNewest: boolean
  loading: boolean
}>()

const emit = defineEmits<{
  close: []
  'attach-file': [file: WorkspaceFile]
  'save-file': [file: WorkspaceFile]
  'select-revision': [revisionId: number]
  'jump-newest': []
  'set-latest': []
  'open-slideshow': [mediaId: number]
  'open-members': [mediaIds: number[], index: number]
  'controls-saved': [result: Record<string, unknown>]
  'refer-item': [reference: Record<string, unknown>]
}>()
const { savedMedia: savedVideo, productionKey, production, productionRef, productionActions, canEdit: canEditVideo, isNamed: isVideoNamed, startEditing: startEditingVideo } = useProductionHero(() => props.viewedRevision, () => props.asset?.id ?? null, () => (props.revisions || []).map(r => r.media_id))

const { getThumbnailUrl, getMediaFileUrl, getMseLoopUrls, getMediaItem, getImageTierUrl } = useMediaApi()
// The viewed version carries the program's props in its sidecars.
const controlsItem = computed(() => {
  const rev = props.viewedRevision
  if (!rev || props.workspaceFile || props.asset?.id == null) return null
  return { ...rev, id: rev.media_id, asset_id: props.asset.id }
})
const showControls = ref(false)
const stageControls = useScalableControls(controlsItem)
const hasControls = computed(() => stageControls.specs.value.length > 0)
const controlsPreview = computed(() => controlsPreviewUrl(controlsItem.value))

// Where the controls sit: whichever side leaves the picture larger. A wide
// picture in a tall panel has spare height, so they go under it; a tall
// picture in a wide panel has spare width, so they go beside it.
const CONTROLS_COLUMN = 288
const bodyRef = ref<HTMLElement | null>(null)
const bodySize = reactive({ width: 0, height: 0 })
const controlsPlace = computed(() => {
  const { width, height } = bodySize
  const rev = props.viewedRevision
  const aspect = rev?.width && rev?.height ? rev.width / rev.height : 1
  if (!width || !height) return { beside: true, deck: 0, columns: 1 }
  const fitted = (w: number, h: number) => Math.max(0, Math.min(w, h * aspect))
  // Under the picture: the height it leaves free, never less than enough to
  // work in, never more than half the panel.
  const deck = Math.round(Math.min(Math.max(height - width / aspect, height * 0.38), height * 0.5))
  const beside = fitted(width - CONTROLS_COLUMN, height) * 1.1 >= fitted(width, height - deck)
  return { beside, deck, columns: !beside && width >= 560 ? 2 : 1 }
})
let bodyObserver: ResizeObserver | null = null
onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !bodyRef.value) return
  bodyObserver = new ResizeObserver(([entry]) => {
    bodySize.width = entry.contentRect.width
    bodySize.height = entry.contentRect.height
  })
  bodyObserver.observe(bodyRef.value)
})
onBeforeUnmount(() => bodyObserver?.disconnect())

// The <MediaContextMenu> itself is mounted once by ChatView.
const contextMenu = useMediaContextMenu()

// The menu's collections, chats and Remove from Project follow the chat's project,
// not whichever project happens to be active. Undefined while unknown.
const chatProjectId = ref<number | null | undefined>(undefined)
watch(() => [props.projectId, props.chatId] as const, async ([explicit, chatId]) => {
  if (explicit !== undefined) { chatProjectId.value = explicit; return }
  chatProjectId.value = undefined
  if (chatId == null || chatId === '') return
  try {
    const { data } = await axios.get(`${getApiBase()}/chats/${chatId}`)
    if (props.chatId === chatId && props.projectId === undefined) chatProjectId.value = toProjectId(data?.project_id)
  } catch { /* fall back to the active project */ }
}, { immediate: true })

const workspaceArchive = computed(() => !!props.workspaceFile && fileKind(props.workspaceFile.name, props.workspaceFile.mime) === 'zip')
const fileControlsRef = ref<HTMLElement | null>(null)
const showVersionMenu = ref(false)
const versionMenuRef = ref<HTMLElement | null>(null)
const overflowButtonRef = ref<HTMLElement | null>(null)

useLightDismiss({
  isOpen: () => showVersionMenu.value,
  inside: () => [versionMenuRef.value],
  close: () => { showVersionMenu.value = false },
})

const reversedRevisions = computed(() => [...props.revisions].reverse())

const artifactFile = computed<WorkspaceFile | undefined>(() => props.viewedRevision ? {
  root: 'chat', path: 'artifact.' + props.viewedRevision.file_format,
  name: props.viewedRevision.filename || 'artifact.' + props.viewedRevision.file_format, size: props.viewedRevision.file_size || 0, mime: props.viewedRevision.mime || '', media_id: props.viewedRevision.media_id,
} : undefined)
// Panel toggled open with nothing to show: neither a previewed file nor an
// artifact asset for this chat.
const isEmpty = computed(() => !props.workspaceFile && !props.asset && !props.loading)

const heroKind = computed(() => {
  if (!props.viewedRevision) return 'image'
  return getMediaType({ file_format: props.viewedRevision.file_format })
})

// --- Video hero: seamless loop + filmstrip transport, same as the slideshow ---

// The audition plays at the slideshow's video volume (the speaker's hover slider).
const { videoVolume } = useMediaPlayback()
const videoRef = ref<HTMLVideoElement | null>(null)
useManagedMediaElement(videoRef)

// The revision carries the hash; the strip and fps probe need the file path,
// which only the media row has.
const videoMedia = ref<{ id: number; file_hash: string; file_path?: string; duration?: number } | null>(null)
watch(() => (heroKind.value === 'video' ? props.viewedRevision?.media_id : null), async (mediaId) => {
  videoMedia.value = null
  if (mediaId == null) return
  try {
    const item = await getMediaItem(mediaId)
    if (props.viewedRevision?.media_id === mediaId) videoMedia.value = item
  } catch { /* plays from the revision hash; no strip */ }
}, { immediate: true })
const videoHash = computed(() => heroKind.value === 'video'
  ? (props.viewedRevision?.media_hash || videoMedia.value?.file_hash || null)
  : null)

const videoActive = ref(true)
onActivated(() => { videoActive.value = true })
onDeactivated(() => {
  videoActive.value = false
  destroyMsePlayback()
})
let msePlayback: MseLoopPlayback | null = null
function destroyMsePlayback() {
  msePlayback?.destroy()
  msePlayback = null
}

watch([videoRef, videoHash, videoActive, () => props.active], ([element, fileHash, active, surfaceActive]) => {
  destroyMsePlayback()
  stopAudition()
  hasAudio.value = null
  if (!element || !fileHash || !active || surfaceActive === false) return
  element.muted = true
  const playback = new MseLoopPlayback(element, getMseLoopUrls(fileHash), {
    shouldPlay: () => videoActive.value && props.active !== false && mobileAutoplayAllowed.value,
    onError: (error: unknown) => {
      if (msePlayback !== playback) return
      // Seamless looping is progressive enhancement; the original file still
      // plays when MSE preparation fails or the codec is unsupported.
      console.warn('[ArtifactStage] Seamless video playback failed, using native loop:', error)
      playback.destroy()
      msePlayback = null
      element.src = getMediaFileUrl(fileHash)
      element.loop = true
      if (videoActive.value && props.active !== false && mobileAutoplayAllowed.value) void element.play().catch(() => {})
    },
  })
  msePlayback = playback
  void playback.start().catch(() => {})
}, { flush: 'post' })
onBeforeUnmount(destroyMsePlayback)

// Sound is an audition: one pass from the top with sound, then back to the
// quiet loop. The loop never ends, so the pass ends when time wraps or runs out.
const auditionActive = ref(false)
const auditionProgress = ref(0)
let auditionLast = 0
function stopAudition() {
  auditionActive.value = false
  auditionProgress.value = 0
  if (videoRef.value) videoRef.value.muted = true
}
function toggleAudition() {
  const el = videoRef.value
  if (!el) return
  if (auditionActive.value) { stopAudition(); return }
  if (msePlayback) msePlayback.seekLogical(0)
  else el.currentTime = 0
  // The speaker's slider floor: a pass with sound is never silent.
  el.volume = Math.max(0.05, videoVolume.value)
  el.muted = false
  auditionLast = 0
  auditionActive.value = true
  auditionProgress.value = 0
  if (el.paused) void el.play().catch(() => stopAudition())
}
// The speaker's hover slider moves the pass that is playing.
watch(videoVolume, (volume) => {
  if (auditionActive.value && videoRef.value) videoRef.value.volume = Math.max(0.05, volume)
})
// Whether the clip has a sound track: unknown (null) until the browser can
// tell, which it does once a little of the quiet loop has played.
const hasAudio = ref<boolean | null>(null)
function detectAudio(el: any) {
  if (hasAudio.value !== null) return
  if (typeof el.mozHasAudio === 'boolean') hasAudio.value = el.mozHasAudio
  else if (el.audioTracks) hasAudio.value = el.audioTracks.length > 0
  else if (typeof el.webkitAudioDecodedByteCount === 'number' && el.currentTime > 0.5) hasAudio.value = el.webkitAudioDecodedByteCount > 0
}
function onVideoTime() {
  const el = videoRef.value
  if (!el) return
  detectAudio(el)
  if (!auditionActive.value) return
  const t = msePlayback?.logicalCurrentTime ?? el.currentTime
  const d = videoTransport.duration.value || el.duration || 0
  if (t + 0.05 < auditionLast || (d > 0 && t >= d - 0.05)) { stopAudition(); return }
  auditionLast = t
  auditionProgress.value = d > 0 ? t / d : 0
}

const videoTransport = useVideoTransport({
  video: videoRef,
  playback: () => msePlayback,
  source: () => (videoMedia.value?.file_path
    ? { filePath: videoMedia.value.file_path, duration: videoMedia.value.duration }
    : null),
})

const showDimensionChip = computed(() =>
  heroKind.value !== 'vector' && heroKind.value !== 'sprite' && heroKind.value !== 'package' && heroKind.value !== 'sheet' && heroKind.value !== 'element' && !!props.viewedRevision?.width && !!props.viewedRevision?.height
)

// A package's cover and a contact sheet are pages you read in place; the
// slideshow is the surface they must never land on. A set or grid opens it
// over its members, from the tile clicked.
const canOpenSlideshow = computed(() => !!props.viewedRevision && !['package', 'sheet', 'set', 'grid', 'element'].includes(heroKind.value))
// Documents, audio and text sit in the file viewer, which has controls of its own.
const heroUsesFileViewer = computed(() => !!props.viewedRevision
  && !['layout', 'vector', 'sprite', 'package', 'sheet', 'video', 'set', 'grid', 'element'].includes(heroKind.value)
  && fileKind(props.viewedRevision.file_format) !== 'image')
// A click on the artwork opens the slideshow, a video's too: play and pause
// sit on its transport bar and Space. A layout is a live page whose clicks stay
// inside its frame, so it keeps the header's button.
const heroOpensSlideshow = computed(() => canOpenSlideshow.value && heroKind.value !== 'layout' && !heroUsesFileViewer.value)
function openSlideshow() {
  if (canOpenSlideshow.value && props.viewedRevision) emit('open-slideshow', props.viewedRevision.media_id)
}
function onHeroClick() {
  if (!heroOpensSlideshow.value) return
  stopAudition()
  openSlideshow()
}
function mediaIdOf(media: any): number | null {
  return media?.id ?? media?.media_id ?? null
}
function openMembers(members: any[], clicked: any) {
  const ids: number[] = []
  let index = 0
  for (const member of members) {
    const id = mediaIdOf(member?.resolved)
    if (id == null) continue
    if (member === clicked) index = ids.length
    ids.push(id)
  }
  if (ids.length) emit('open-members', ids, index)
}
function onSetItemSelect({ item, setData }: any) {
  openMembers(setData?.items || [], item)
}
// Row by row, as the grid reads.
function onGridCellSelect({ cell, gridData }: any) {
  const ordered = [...(gridData?.cells || [])].sort((a: any, b: any) => a.row - b.row || a.col - b.col)
  openMembers(ordered, cell)
}

// A narrow panel folds the header's markers.
const narrow = ref(false)
let resizeObserver: ResizeObserver | null = null
onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !rootRef.value) return
  resizeObserver = new ResizeObserver(([entry]) => { narrow.value = entry.contentRect.width < 520 })
  resizeObserver.observe(rootRef.value)
})
onBeforeUnmount(() => resizeObserver?.disconnect())

let unmounted = false
onBeforeUnmount(() => { unmounted = true })
// An image version loads like the slideshow's picture: thumbnail, then the
// screen tier, by hash so the media cache keeps them; the versions either side
// stay warm so stepping through them paints at once.
function tieredImage(rev: ArtifactRevision | null | undefined) {
  if (!rev?.media_hash || fileKind(rev.file_format) !== 'image') return null
  const item = { id: rev.media_id, file_hash: rev.media_hash, file_format: rev.file_format, width: rev.width, height: rev.height, file_size: rev.file_size }
  return isTieredImage(item) ? item : null
}
const heroImage = computed(() => tieredImage(props.viewedRevision))
const { src: heroSrc } = useProgressiveImage(heroImage, {
  loadScreen: (url: string) => preloadAndDecodeImage(url, { heavy: !url.includes('/variant/'), priority: 'high' }),
  isWarm: isDecodedImageReady,
})
watch(() => [props.viewedRevisionId, props.revisions.length, props.active] as const, async () => {
  const current = heroImage.value
  if (!current || props.active === false) return
  const viewed = props.viewedRevisionId
  // A lock or deletion meanwhile (or a cancelled load) warms nothing more.
  const generation = decodedImageEvictionGeneration()
  if (!await preloadAndDecodeImage(getImageTierUrl(current, 'screen'), { priority: 'high', heavy: tierServesOriginal(current, 'screen') })) return
  if (unmounted || props.viewedRevisionId !== viewed || generation !== decodedImageEvictionGeneration()) return
  const index = props.revisions.findIndex(rev => rev.id === viewed)
  for (const neighbor of nearbyPreloadIndices(index, props.revisions.length, -1, 2)) {
    const item = tieredImage(props.revisions[neighbor])
    if (item) void preloadAndDecodeImage(getImageTierUrl(item, 'screen'), { heavy: tierServesOriginal(item, 'screen') })
  }
}, { immediate: true })

const rootRef = ref<HTMLElement | null>(null)
// Widgets that use the arrows themselves keep them; any control keeps Space.
const ARROW_WIDGETS = '[role="radio"],[role="radiogroup"],[role="tab"],[role="tablist"],[role="slider"],[role="menu"],[role="menuitem"],[role="listbox"],[role="option"]'
function stepRevision(delta: number) {
  const index = props.revisions.findIndex(rev => rev.id === props.viewedRevisionId)
  const next = props.revisions[index + delta]
  if (index !== -1 && next) emit('select-revision', next.id)
}
function onKeydown(event: KeyboardEvent) {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
  // A menu or dialog over the page owns the keys.
  if (hasEscapeLayer()) return
  // Keys forwarded from a layout or package frame carry the frame's target, or none.
  const target = event.target as HTMLElement | null
  if (target?.closest?.('input,textarea,select,[contenteditable]:not([contenteditable="false"])')) return
  if (event.key === 'Escape') {
    consumeEscape(event)
    if (showVersionMenu.value) showVersionMenu.value = false
    else emit('close')
    return
  }
  if (target !== rootRef.value && target?.closest?.(ARROW_WIDGETS)) return
  if (props.workspaceFile || !props.viewedRevision) return
  // Inside the file viewer, arrows and Space scroll and play what it shows.
  if (heroUsesFileViewer.value && target !== rootRef.value) return
  if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
    event.preventDefault()
    stepRevision(event.key === 'ArrowLeft' ? -1 : 1)
  } else if (event.key === ' ' && heroKind.value === 'video' && !target?.closest?.('button,a,summary')) {
    event.preventDefault()
    if (productionRef.value) productionRef.value.togglePlayback()
    else videoTransport.togglePlayback()
  } else if (event.key === 'Enter' && canOpenSlideshow.value && !target?.closest?.('button,a,summary')) {
    event.preventDefault()
    stopAudition()
    openSlideshow()
  }
}

function contextMenuTarget() {
  const mediaId = props.viewedRevision?.media_id
  if (!mediaId) return null
  return {
    mediaId,
    mediaIds: [mediaId],
    assetId: props.asset?.id,
    assetIds: props.asset?.id ? [props.asset.id] : [],
    projectId: chatProjectId.value,
    // A video with hand edits not saved yet leaves as the version they become.
    settle: production.value && productionRef.value ? savedVideo : undefined,
  }
}

function onHeroContextMenu(event: MouseEvent) {
  // The previous version is still on screen: its menu would act on the next.
  if ((event.target as HTMLElement | null)?.closest?.('[data-swap-pending]')) {
    event.preventDefault()
    return
  }
  const target = contextMenuTarget()
  if (!target) return
  contextMenu.show({ event, ...target })
}

function onOverflowClick(event?: MouseEvent) {
  // The menu closes on any document click, and this click is still on its
  // way up the tree — so it would open and close in the same beat.
  event?.stopPropagation()
  const target = contextMenuTarget()
  if (!target) return
  const rect = overflowButtonRef.value?.getBoundingClientRect()
  contextMenu.showAt({
    x: rect ? rect.right : 0,
    y: rect ? rect.bottom + 4 : 0,
    ...target,
  })
}

const { downloadFromResponse, downloadUrl } = useDesktopDownload()
const videoTitleRef = ref<InstanceType<typeof VideoTitle> | null>(null)
// The print the Export dialog is open for; null when it's closed.
const exportItem = ref<Record<string, any> | null>(null)

async function downloadRevision() {
  const rev = props.viewedRevision
  if (!rev) return
  const title = videoTitleRef.value?.name() || props.asset?.title
  const base = (title || 'artifact').replace(/[\\/:*?"<>|]+/g, '-')
  // Unsaved control changes become a version first, so every file that
  // leaves has a version behind it. A save already on its way is waited for,
  // and the file is that new version's, whatever is viewed by then.
  let mediaId = rev.media_id
  if (stageControls.dirty.value) {
    const joined = stageControls.saving.value
    try {
      const saved = await stageControls.save({ chatId: props.chatId ?? null })
      if (saved) {
        mediaId = saved.media_id as number
        if (!joined) {
          addToast(`Saved version ${saved.revision_number}`, 'success')
          emit('controls-saved', saved)
        }
      }
    } catch (error: any) {
      if (!joined) addToast(error?.response?.data?.detail || 'Could not save', 'error')
      return
    }
  }
  // A video's file is what is on screen, hand edits and all.
  let format = rev.file_format
  if (production.value && productionRef.value) {
    const id = await savedVideo()
    if (id == null) return
    if (id !== mediaId) format = 'mp4'
    mediaId = id
  }
  // A print's file is a preview; it exports at full size from its program.
  if (isScalableImage(rev)) {
    try {
      exportItem.value = await getMediaItem(mediaId)
    } catch {
      addToast('Could not open Export. Please try again.', 'error')
    }
    return
  }
  // Under the name it has now, not the one its file was first given.
  downloadUrl(getMediaFileUrl(mediaId), !title && rev.filename && format === rev.file_format ? rev.filename : `${base}.${format}`)
}
const downloadingPackage = ref(false)

async function downloadPackage(format: 'zip' | 'pdf') {
  const mediaId = props.viewedRevision?.media_id
  if (!mediaId || downloadingPackage.value) return
  downloadingPackage.value = true
  try {
    const response = await axios.post(
      `${getApiBase()}/media/${mediaId}/package-export`,
      { format },
      { responseType: 'blob' },
    )
    const disposition = response.headers['content-disposition'] || ''
    const match = disposition.match(/filename="([^"]+)"/)
    await downloadFromResponse(response.data, match ? match[1] : `package.${format}`)
  } catch (error) {
    console.error('Failed to export package:', error)
    addToast(`Could not download the package ${format.toUpperCase()}. Please try again.`, 'error')
  } finally {
    downloadingPackage.value = false
  }
}

const kindLabel = computed(() => {
  const kind = heroKind.value
  if (kind === 'vector') return 'SVG'
  if (kind === 'sheet') return 'Contact sheet'
  return kind.charAt(0).toUpperCase() + kind.slice(1)
})

const versionSubline = computed(() => {
  const n = props.revisions.length
  if (props.onNewest) return `${n} version${n === 1 ? '' : 's'}`
  return `viewing v${props.viewedRevision?.revision_number} of ${n}`
})

function selectVersion(revisionId: number) {
  showVersionMenu.value = false
  emit('select-revision', revisionId)
}
</script>
