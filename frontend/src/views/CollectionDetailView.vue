<template>
  <div class="relative flex h-full flex-col">
    <CompareMode
      v-if="compareState.active"
      :left-item="compareState.leftItem"
      :right-item="compareState.rightItem"
      :loading="compareState.loading"
      :error="compareState.error"
      @close="exitCompare"
      @swap="swapCompareImages"
    />
    <SlideshowMode
      v-if="slideshowState.active"
      :total-count="slideshowState.totalCount"
      :start-index="slideshowState.startIndex"
      :page-provider="slideshowState.pageProvider"
      :inline="true"
      @close="exitSlideshow"
      @update:current-media-id="updateCurrentMediaId"
    />
    <Sheet :show="moveProjectOpen" title="Move to project" @close="moveProjectOpen = false">
      <ProjectPickerSubmenu v-if="moveProjectOpen" mode="move" :current-project-id="collection?.project_id" @select="moveCollectionToProject" />
    </Sheet>
    <AssetSelectionSheet :show="addAssetsSection !== null" :project-id="collection ? (collection.project_id ?? null) : undefined" :saving="addingAssets" @close="addAssetsSection = null" @select="addSectionAssets" />
    <RenameSheet :show="renameOpen" :name="collection?.name || ''" label="Rename collection" @close="renameOpen = false" @save="renameCollection" />

    <PageHeader v-show="!isCompact && !slideshowState.active && collection">
      <template #title>
        <input
          v-if="isEditingCollectionName || (editedName && !isCompact)"
          ref="collectionNameInputRef"
          v-model="editedName"
          class="-ml-2 min-w-[6ch] max-w-80 [field-sizing:content] rounded-md border border-transparent bg-transparent px-2 py-1 font-brand text-[18px] leading-6 font-semibold text-content outline-none transition-colors hover:bg-overlay-subtle focus:bg-overlay-subtle focus:border-accent"
          placeholder="Name this collection..."
          @blur="handleCollectionNameBlur"
          @keydown.enter.prevent="saveCollectionName"
          @keydown.esc.prevent="cancelCollectionNameEdit"
        />
        <span v-else-if="editedName">{{ editedName }}</span>
        <button
          v-else
          class="bg-transparent text-left text-content-muted/70 outline-none transition-colors hover:text-content-secondary"
          @click="!isCompact && startCollectionNameEdit()"
        >
          Name this collection...
        </button>
      </template>
      <template v-if="loneSection" #meta>
        <span class="whitespace-nowrap font-mono tabular-nums">{{ assetCountLabel(loneSection) }}</span>
      </template>
      <template v-if="loneSection" #actions>
        <Button size="sm" class="h-9" @click="addAssetsSection = loneSection.id">
          <template #icon><PlusIcon class="h-icon-nav w-icon-nav" /></template>
          Add assets
        </Button>
      </template>
      <template #menu>
        <div class="relative">
          <OverflowButton ref="collectionMenuButtonRef" size="lg" label="Collection actions" @click="toggleCollectionMenu" />

          <div
            v-if="collectionMenuOpen"
            ref="collectionMenuRef" data-escape-layer
            class="absolute right-0 top-11 z-menu min-w-[180px] overflow-hidden rounded-lg border border-edge-subtle bg-surface shadow-lg"
          >
            <button
              class="flex w-full items-center gap-3 px-4 py-3 text-left text-sm text-red-400 transition-colors hover:bg-red-500/10"
              @click="handleCollectionMenuDeleteCollection"
            >
              <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="h-icon-inline w-icon-inline">
                <path fill-rule="evenodd" d="M8.75 1A2.75 2.75 0 006 3.75v.443c-.795.077-1.584.176-2.365.298a.75.75 0 10.23 1.482l.149-.022.841 10.518A2.75 2.75 0 007.596 19h4.807a2.75 2.75 0 002.742-2.53l.841-10.52.149.023a.75.75 0 00.23-1.482A41.03 41.03 0 0014 4.193V3.75A2.75 2.75 0 0011.25 1h-2.5z" clip-rule="evenodd" />
              </svg>
              <span>Delete collection</span>
            </button>
          </div>
        </div>
      </template>
    </PageHeader>

    <div v-show="!slideshowState.active" ref="scrollerRef" data-own-drag-scroll v-bind="slideSelect.attrs.value" v-on="slideSelect.on" class="flex-1 overflow-y-auto py-section compact:pt-0" :class="[{ 'pb-24': multiSelectMode && selectedItemIds.length > 0 }, loneSection ? '!pt-0' : '']">
      <div v-if="loading" class="px-page py-20 text-center text-content-muted">Loading collection...</div>
      <div v-else-if="!collection" class="px-page py-20 text-center text-content-muted">Collection not found.</div>
      <TransitionGroup v-else tag="div" class="space-y-section">
        <section
          v-for="section in displaySections"
          :key="section.id"
          :ref="(el) => setSectionRef(section.id, el)"
          data-collection-section="true"
          class="relative transition-colors"
          :class="[
            loneSection && loneSection.id === section.id ? 'group/head' : '',
            sectionDragCollapsed && dragState.sectionDragId === section.id ? 'opacity-40' : ''
          ]"
          @dragover.prevent="handleSectionContainerDragOver(section, $event)"
          @drop.prevent="handleSectionContainerDrop(section, $event)"
        >
          <!-- Section micro-label row: same drag/rename handlers as the old
               pill, restyled to the sentence-case label grammar with a mono
               count on the right. -->
          <!-- A lone unnamed section has no band of its own on desktop: its count
               and Add assets live in the page header, and the naming affordance
               floats over the matte's corner on hover and focus. -->
          <div
            class="group/head select-none"
            :class="[
              loneSection && loneSection.id === section.id
                ? 'absolute left-2 top-2 z-chrome'
                : quietSection && quietSection.id === section.id
                  ? 'relative flex items-center gap-2 px-page pb-1.5 compact:min-h-11 compact:gap-1 compact:pb-0'
                  : 'relative flex items-center gap-2 px-page pb-1.5 compact:min-h-12 compact:gap-1 compact:border-b compact:border-edge-subtle compact:bg-surface compact:pb-0',
              !dragState.item && !(loneSection && loneSection.id === section.id) ? 'cursor-grab active:cursor-grabbing' : '',
            ]"
            :draggable="!(loneSection && loneSection.id === section.id)"
            @dragstart.stop="onSectionDragStart(section, $event)"
            @dragend="onSectionDragEnd"
            @dragover.stop.prevent="handleSectionHeaderDragOver(section, $event)"
            @drop.stop.prevent="commitSectionDrop()"
          >
            <div class="flex min-w-0 flex-1 items-center justify-start">
              <input
                v-if="sectionEditingId === section.id"
                v-model="sectionNames[section.id]"
                :ref="(el) => setSectionInputRef(section.id, el)"
                :style="{ width: getSectionLabelWidth(section) }"
                class="compact:min-h-11 rounded-md bg-field px-1.5 text-left text-sm font-semibold text-content outline-none"
                @blur="saveSection(section)"
                @keydown.enter.prevent="saveSection(section)"
                @keydown.esc.prevent="cancelSectionEdit(section)"
              />
              <button
                v-else
                class="group/name min-w-0 compact:min-h-11 compact:min-w-11 compact:px-2 truncate text-left text-sm font-semibold text-content transition-colors"
                :class="quietSection && quietSection.id === section.id ? 'compact:-ml-2' : 'compact:-ml-1'"
                @click.stop="startSectionEdit(section)"
              >
                <span v-if="section.name" class="truncate">{{ section.name }}</span>
                <span v-else class="flex items-center gap-1.5 text-xs font-normal text-content-muted transition-[color,opacity] group-hover/name:text-content-secondary opacity-0 group-hover/head:opacity-100 group-focus-visible/name:opacity-100 compact:opacity-100" :class="[loneSection && loneSection.id === section.id ? 'rounded-md bg-matte/80 px-2 py-1 backdrop-blur-sm' : '', compactAddSection && compactAddSection.id === section.id ? 'compact:text-[11px]' : '']">
                  <span class="truncate">Name this section…</span>
                  <PencilIcon class="h-3 w-3 flex-none opacity-70" :stroke-width="1.75" aria-hidden="true" />
                </span>
              </button>
            </div>
            <div v-if="!(loneSection && loneSection.id === section.id)" class="flex flex-none items-center gap-1">
              <span class="whitespace-nowrap font-mono text-[11px] tabular-nums text-content-tertiary" :class="quietSection && quietSection.id === section.id ? 'text-xs' : ''">{{ assetCountLabel(section) }}</span>
              <!-- A phone collection's single unnamed section is one quiet line: the add is text, not a filled glyph. -->
              <button
                v-if="quietSection && quietSection.id === section.id"
                type="button"
                class="-mr-2 whitespace-nowrap rounded-md px-2 text-xs font-medium text-content-secondary transition-colors hover:bg-overlay-subtle hover:text-content min-h-11 min-w-11"
                @click="addAssetsSection = section.id"
              >Add assets</button>
              <!-- The view's one primary add: a phone collection with a single named section has no page header, so it is the filled glyph here. -->
              <button
                v-else-if="compactAddSection && compactAddSection.id === section.id"
                type="button"
                :class="[compactIconButton, compactPrimaryCreate]"
                aria-label="Add assets"
                title="Add assets"
                @click="addAssetsSection = section.id"
              >
                <PlusIcon :class="compactIcon" />
              </button>
              <!-- Tertiary: a section's own add; the view's one primary is in the page header (desktop). -->
              <button v-else-if="!isCompact || (section.items || []).length" class="-mr-2 compact:-mr-1 whitespace-nowrap rounded-md px-2 py-1 text-xs font-medium text-content-secondary transition-colors hover:bg-overlay-subtle hover:text-content compact:min-h-11 compact:min-w-11" @click="addAssetsSection = section.id">Add assets</button>
            </div>
          </div>

          <div
            v-if="!(sectionDragCollapsed && dragState.sectionDragId === section.id)"
            class="relative select-none bg-matte p-0.5"
            :class="[sectionDragCollapsed ? '' : 'min-h-[120px]']"
            @dragover.stop.prevent="handleSectionBodyDragOver(section, $event)"
            @drop.stop.prevent="commitSectionBodyDrop(section, $event)"
          >
            <div
              v-if="!(layoutRows[section.id] || []).length && !(isCompact && compactAddSection)"
              class="flex h-[116px] items-center justify-center text-xs text-content-muted"
            >
              <button v-if="isCompact" class="min-h-11 px-4 text-accent-hi" @click="addAssetsSection = section.id">Add assets</button>
              <span v-else>Drop assets here</span>
            </div>
            <div class="space-y-0.5">
              <div
                v-for="(row, rowIndex) in sectionDragCollapsed ? (layoutRows[section.id] || []).slice(0, 1) : (layoutRows[section.id] || [])"
                :key="`${section.id}-${rowIndex}`"
                class="flex gap-0.5"
              >
                <div
                  v-for="item in row.items"
                  :key="String(item.id)"
                  :ref="(el) => setTileRef(section.id, item, el)"
                  class="group relative overflow-hidden rounded-media text-left"
                  :class="[
                    item.__placeholder ? 'bg-overlay-medium' : 'cursor-grab select-none bg-matte active:cursor-grabbing',
                    !item.__placeholder && selectedItemIds.includes(item.id) ? 'ring-2 ring-selection ring-inset' : ''
                  ]"
                  :style="{ width: `${item._layoutWidth}px`, height: `${row.height}px` }"
                  @click="!item.__placeholder && handleItemClick(section, item, $event)"
                  @contextmenu.stop.prevent="!item.__placeholder && handleItemContextMenu(section, item, $event)"
                  @dragover.stop.prevent="handleItemOrPlaceholderDragOver(section, item, $event)"
                  @drop.stop.prevent="handleItemOrPlaceholderDrop(section, item, $event)"
                  @dragstart.stop="!item.__placeholder && onItemDragStart(section, item, $event)"
                  @dragend.stop="onItemDragEnd()"
                  :draggable="!item.__placeholder"
                  :data-touch-drag="item.__placeholder ? undefined : ''"
                  :data-slide-select="item.__placeholder ? undefined : item.id"
                >
                  <div
                    :data-collection-item="item.__placeholder ? undefined : 'true'"
                    class="h-full w-full"
                  >
                    <MediaImage
                      :media-id="mediaIdOf(item)"
                      :asset-id="item.__placeholder ? undefined : assetIdOf(item)"
                      :file-hash="item.file_hash"
                      :file-path="item.file_path"
                      :file-format="item.file_format"
                      :is-video="item.file_format && ['mp4','webm','mov','avi','mkv','ogg'].includes(item.file_format)"
                      thumbnail
                      thumbnail-mode="fit"
                      :thumbnail-size="512"
                      :contain="true"
                      background-class="bg-matte"
                      :draggable="false"
                      :enable-context-menu="false"
                      container-class="h-full w-full"
                      img-class="h-full w-full object-contain"
                    />
                  </div>
                  <div
                    v-if="item.__placeholder"
                    class="pointer-events-none absolute inset-0 rounded-media ring-2 ring-inset ring-selection/70"
                  />
                  <!-- State glyphs sit on the picture's bottom-right corner, as in the
                       browser, not on the matte around a contained picture. -->
                  <TileMarkers
                    v-if="!item.__placeholder && item.markers && item.markers.length > 0"
                    :markers="item.markers"
                    class="absolute z-chrome"
                    :style="markerInset(item, item._layoutWidth, row.height)"
                  />
                  <!-- Selection checkbox - visible on hover or when selected -->
                  <div
                    v-if="!item.__placeholder"
                    :class="[
                      'absolute top-1.5 left-1.5 z-10 transition-opacity',
                      selectedItemIds.includes(item.id) ? 'opacity-100' : 'opacity-0 group-hover:opacity-100'
                    ]"
                    @click.stop="handleCheckboxClick(section, item, $event)"
                  >
                    <div :class="[
                      'w-5 h-5 bg-black/55 backdrop-blur-md border-2 rounded-md flex items-center justify-center transition-all cursor-pointer',
                      selectedItemIds.includes(item.id) ? 'bg-selection border-selection' : 'border-edge-strong hover:border-edge-strong'
                    ]">
                      <svg v-if="selectedItemIds.includes(item.id)" class="w-4 h-4 text-content" fill="none" viewBox="0 0 24 24" stroke-width="3" stroke="currentColor" data-stroke="own">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12.75l6 6 9-13.5" />
                      </svg>
                    </div>
                  </div>
                </div>
              </div>
            </div>
            <div
              v-if="sectionDragCollapsed && (layoutRows[section.id] || []).length > 1"
              class="pt-1 text-center text-xs text-content-muted"
            >
              and <span class="font-mono tabular-nums">{{ (layoutRows[section.id] || []).slice(1).reduce((sum, r) => sum + r.items.length, 0) }}</span> more
            </div>
          </div>
        </section>

      </TransitionGroup>
    </div>

    <Transition name="fade">
      <div
        v-if="dragState.item"
        class="pointer-events-none absolute bottom-6 left-0 right-0 z-chrome flex items-center justify-center gap-3"
      >
        <div
          class="pointer-events-auto rounded-lg border px-5 py-2.5 shadow-lg transition-all"
          :class="dragState.newSectionHover ? 'border-accent bg-accent text-accent-on shadow-accent/30' : 'border-edge bg-surface-raised text-content shadow-black/40'"
          @dragenter.prevent="dragState.newSectionHover = true"
          @dragover.prevent="handleNewSectionDragOver"
          @dragleave="handleNewSectionDragLeave"
          @drop.prevent="createSectionFromDrop($event)"
        >
          <div class="flex items-center gap-2 text-sm font-medium">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
              <path d="M10.75 4.75a.75.75 0 00-1.5 0v4.5h-4.5a.75.75 0 000 1.5h4.5v4.5a.75.75 0 001.5 0v-4.5h4.5a.75.75 0 000-1.5h-4.5v-4.5z" />
            </svg>
            Create new section
          </div>
        </div>
        <div
          class="pointer-events-auto rounded-lg border px-5 py-2.5 shadow-lg transition-all"
          :class="dragState.removeFromCollectionHover ? 'border-red-500 bg-red-600 text-white shadow-red-500/30' : 'border-edge bg-surface-raised text-content shadow-black/40'"
          @dragenter.prevent="dragState.removeFromCollectionHover = true"
          @dragover.prevent="handleRemoveFromCollectionDragOver"
          @dragleave="handleRemoveFromCollectionDragLeave"
          @drop.prevent="removeFromCollectionDrop($event)"
        >
          <div class="flex items-center gap-2 text-sm font-medium">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
              <path fill-rule="evenodd" d="M8.75 1A2.75 2.75 0 006 3.75v.443c-.795.077-1.584.176-2.365.298a.75.75 0 10.23 1.482l.149-.022.841 10.518A2.75 2.75 0 007.596 19h4.807a2.75 2.75 0 002.742-2.53l.841-10.52.149.023a.75.75 0 00.23-1.482A41.03 41.03 0 0014 4.193V3.75A2.75 2.75 0 0011.25 1h-2.5z" clip-rule="evenodd" />
            </svg>
            Remove from collection
          </div>
        </div>
      </div>
    </Transition>

    <Transition name="fade">
      <div
        v-if="dragState.sectionDragId"
        class="pointer-events-none absolute bottom-6 left-0 right-0 z-chrome flex items-center justify-center gap-3"
      >
        <div
          v-if="!draggedSectionIsDefault"
          class="pointer-events-auto rounded-lg border px-5 py-2.5 shadow-lg transition-all"
          :class="dragState.explodeSectionHover ? 'border-accent bg-accent text-accent-on shadow-accent/30' : 'border-edge bg-surface-raised text-content shadow-black/40'"
          @dragenter.prevent="dragState.explodeSectionHover = true"
          @dragover.prevent="dragState.explodeSectionHover = true"
          @dragleave="handleExplodeSectionDragLeave"
          @drop.prevent="explodeSectionDrop()"
        >
          <div class="flex items-center gap-2 text-sm font-medium">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
              <path fill-rule="evenodd" d="M4.25 2A2.25 2.25 0 002 4.25v2.5A2.25 2.25 0 004.25 9h2.5A2.25 2.25 0 009 6.75v-2.5A2.25 2.25 0 006.75 2h-2.5zm0 9A2.25 2.25 0 002 13.25v2.5A2.25 2.25 0 004.25 18h2.5A2.25 2.25 0 009 15.75v-2.5A2.25 2.25 0 006.75 11h-2.5zm9-9A2.25 2.25 0 0011 4.25v2.5A2.25 2.25 0 0013.25 9h2.5A2.25 2.25 0 0018 6.75v-2.5A2.25 2.25 0 0015.75 2h-2.5zm0 9A2.25 2.25 0 0011 13.25v2.5A2.25 2.25 0 0013.25 18h2.5A2.25 2.25 0 0018 15.75v-2.5A2.25 2.25 0 0015.75 11h-2.5z" clip-rule="evenodd" />
            </svg>
            Explode section
          </div>
        </div>
        <div
          class="pointer-events-auto rounded-lg border px-5 py-2.5 shadow-lg transition-all"
          :class="dragState.deleteSectionHover ? 'border-red-500 bg-red-600 text-white shadow-red-500/30' : 'border-edge bg-surface-raised text-content shadow-black/40'"
          @dragenter.prevent="dragState.deleteSectionHover = true"
          @dragover.prevent="dragState.deleteSectionHover = true"
          @dragleave="handleDeleteSectionDragLeave"
          @drop.prevent="deleteSectionDrop()"
        >
          <div class="flex items-center gap-2 text-sm font-medium">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
              <path fill-rule="evenodd" d="M8.75 1A2.75 2.75 0 006 3.75v.443c-.795.077-1.584.176-2.365.298a.75.75 0 10.23 1.482l.149-.022.841 10.518A2.75 2.75 0 007.596 19h4.807a2.75 2.75 0 002.742-2.53l.841-10.52.149.023a.75.75 0 00.23-1.482A41.03 41.03 0 0014 4.193V3.75A2.75 2.75 0 0011.25 1h-2.5z" clip-rule="evenodd" />
            </svg>
            Delete section
          </div>
        </div>
      </div>
    </Transition>

    <MediaContextMenu />

    <MultiSelectActionBar
      :visible="multiSelectMode && selectedItemIds.length > 0"
      :selected-count="selectedItemIds.length"
      :total-count="totalAssetCount"
      :markers="markersData"
      :active-marker-ids="activeMarkerIds"
      :in-collection="true"
      :first-selected-item="selectedItems[0] || null"
      :selected-items="selectedItems"
      @clear="selectNone"
      @select-all="selectAll"
      @toggle-marker="handleToggleMarker"
      @add-tags="openTagPicker"
      @add-to-collection="showCollectionPicker = true"
      @download="handleExport"
      @delete="handleBulkMoveToTrash"
    />

    <CollectionPicker
      :visible="showCollectionPicker"
      :media-ids="selectedMediaIds"
      :asset-ids="selectedItemIds"
      @close="showCollectionPicker = false"
      @saved="handleCollectionsAdded"
    />

    <TagPickerPopover
      :visible="showTagEditor"
      :anchor="tagPickerAnchor"
      :media-ids="selectedMediaIds"
      :asset-ids="selectedItemIds"
      :current-tag-counts="currentTagCounts"
      @close="showTagEditor = false"
    />

    <ExportModal
      :show="showExportModal"
      :media-ids="selectedMediaIds"
      :media-items="selectedPayloadItems"
      @close="showExportModal = false"
    />
  </div>
</template>

<script setup>
import { consumeEscape, hasEscapeLayer, isTopmostEscapeLayer } from '../utils/escapeLayers'
import { computed, nextTick, onMounted, onUnmounted, onActivated, onDeactivated, reactive, ref, watch } from 'vue'
import { setCompactTitle, setCompactMenu } from '../composables/useCompactChrome'
import { useViewport } from '../composables/useViewport'
import { useLightDismiss } from '../composables/useLightDismiss'
import { useGlobalKeyboardShortcuts } from '../composables/useGlobalKeyboardShortcuts'
import RenameSheet from '../components/compact/RenameSheet.vue'
import Sheet from '../components/ui/Sheet.vue'
import PageHeader from '../components/ui/PageHeader.vue'
import OverflowButton from '../components/ui/OverflowButton.vue'
import { PencilIcon, PlusIcon } from '@heroicons/vue/24/outline'
import { compactIcon, compactIconButton, compactPrimaryCreate } from '../components/compact/headerStyles'
import Button from '../components/ui/Button.vue'
import ProjectPickerSubmenu from '../components/ProjectPickerSubmenu.vue'
import { useEntityMove } from '../composables/useEntityMove'
import AssetSelectionSheet from '../components/AssetSelectionSheet.vue'
import { useRoute, useRouter } from 'vue-router'
import MultiSelectActionBar from '../components/MultiSelectActionBar.vue'
import CollectionPicker from '../components/CollectionPicker.vue'
import TagPickerPopover from '../components/TagPickerPopover.vue'
import ExportModal from '../components/ExportModal.vue'
import { MediaContextMenu, MediaImage, TileMarkers } from '../components/media'
import CompareMode from '../components/CompareMode.vue'
import { useCompare } from '../composables/useCompare'
import SlideshowMode from '../components/SlideshowMode.vue'
import { useSlideSelect } from '../composables/useSlideSelect'
import { useCollectionMultiSelect } from '../composables/useCollectionMultiSelect'
import { useMediaContextMenu } from '../composables/useMediaContextMenu'
import { useMediaApi } from '../composables/useMediaApi'
import { useAssetApi } from '../composables/useAssetApi'
import { useAssetTrash } from '../composables/useAssetTrash'
import { useToasts } from '../composables/useToasts'
import { createDragPreview, createSectionDragPreview, cleanupSectionDragPreview, handleDragEnd as handleDragPreviewEnd } from '../composables/useDragPreview'
import { useSlideshow } from '../composables/useSlideshow'
import { useTheme } from '../composables/useTheme'
import { useWebSocket } from '../composables/useWebSocket'
import { assetIdOf, mediaIdOf } from '../utils/assetIdentity'
import { TILE_GAP_PX, tileColumns, tileWidth } from '../utils/tileGrid'

const { on } = useWebSocket()
const route = useRoute()
const router = useRouter()
const { resolvedTheme } = useTheme()
const mediaContextMenu = useMediaContextMenu()
const {
  createCollectionSection,
  deleteCollection,
  restoreCollection,
  deleteCollectionSection,
  getCollection,
  getMarkers,
  getThumbnailUrl,
  reorderCollectionSections,
  updateCollection,
  updateCollectionSection
} = useMediaApi()
const {
  getAssetBrowserItem,
  addToCollection,
  bulkMarker: bulkMarkerOperation,
  bulkMoveCollectionItems,
  bulkRemoveFromCollection,
  moveCollectionItem,
  removeFromCollectionSection: removeMediaFromCollectionSection,
} = useAssetApi()
const { removeAssets } = useAssetTrash()
const { addToast } = useToasts()
const { compareState, exitCompare, swapImages: swapCompareImages } = useCompare({ contextMenu: true })
const { slideshowState, enterSlideshow, exitSlideshow, updateCurrentMediaId } = useSlideshow()

const markersData = ref([])
const showCollectionPicker = ref(false)
const showTagEditor = ref(false)
const tagPickerAnchor = ref(null)

function openTagPicker(anchorEl = null) {
  tagPickerAnchor.value = anchorEl instanceof HTMLElement ? anchorEl : null
  showTagEditor.value = true
}
const showExportModal = ref(false)

const loading = ref(false)
const collection = ref(null)
const editedName = ref('')
const isEditingCollectionName = ref(false)
const collectionNameInputRef = ref(null)
const collectionMenuOpen = ref(false)
const collectionMenuButtonRef = ref(null)
const collectionMenuRef = ref(null)
const sectionEditingId = ref(null)
const scrollerRef = ref(null)
const sectionNames = reactive({})
const sectionInputRefs = new Map()
const sectionRefs = new Map()
const tileRefs = new Map()
const sectionMetrics = reactive({})
const sectionElementIds = new WeakMap()
let sectionResizeObserver = null
let scrollerResizeObserver = null
let pendingItemDragCleanup = null
let pendingSectionFallbackCommit = null
const sectionDragCollapsed = ref(false) // delayed flag so collapse doesn't abort the drag
let autoScrollFrame = null
let autoScrollClientY = null
// --- Drag threshold & hysteresis tracking ---
let lastEnteredItemId = null   // ID of item pointer is currently over
let itemEntryEdge = null       // 'left' | 'right' — side the pointer entered from
let lastReflowPointer = null   // { x, y } at time of last item target change
let lastSectionReflowPointer = null // { x, y } at time of last section target change
let lastSectionPointerY = null     // tracks every dragover for direction detection
let scrollToSectionAfterDrop = null // section ID to scroll into view after drop
const HYSTERESIS_DISTANCE = 16 // px of actual pointer travel required after a reflow
const ITEM_THRESHOLD = 0.25    // 25% penetration into item before nudging
const DOT_GRID_PITCH = 16
const DOT_GRID_CENTER = DOT_GRID_PITCH / 2
const containerWidth = ref(1200)
const dragState = reactive({
  item: null,
  section: null,
  targetSectionId: null,
  targetIndex: null,
  targetSide: null,
  sectionDragId: null,
  sectionTargetId: null,
  sectionTargetIndex: null,
  newSectionHover: false,
  removeFromCollectionHover: false,
  deleteSectionHover: false,
  explodeSectionHover: false,
  committing: false
})
const slideshowItemCache = new Map()
const transparentDragImage = typeof Image !== 'undefined'
  ? (() => {
      const image = new Image()
      image.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='
      return image
    })()
  : null

const {
  multiSelectMode,
  selectedItemIds,
  handleItemClick: handleMultiSelectClick,
  handleToggleSelection,
  lastClickedItem,
  lastClickedAction,
  selectAll,
  selectNone,
  pruneSelection,
  selectedItems,
  activeMarkerIds,
  currentTagCounts,
  selectedItemSectionMap,
  createKeyboardHandler
} = useCollectionMultiSelect({ collection, markers: markersData })

// The pickers act on the selection; with it gone they have nothing to act on.
watch(() => selectedItemIds.value.length, count => {
  if (count > 0) return
  showTagEditor.value = false
  showCollectionPicker.value = false
})

const multiSelectKeyboardHandler = createKeyboardHandler()
const slideSelect = useSlideSelect({
  active: () => multiSelectMode.value,
  isSelected: id => selectedItemIds.value.includes(id),
  toggle: id => handleToggleSelection(id),
})

function logCollectionDnD(eventName, payload = {}) {
  const timestamp = new Date().toISOString()
  console.log(`[CollectionDnD ${timestamp}] ${eventName}`, {
    collectionId: collection.value?.id ?? null,
    dragState: {
      item: dragState.item ? { ...dragState.item } : null,
      targetSectionId: dragState.targetSectionId,
      targetIndex: dragState.targetIndex,
      targetSide: dragState.targetSide,
      sectionDragId: dragState.sectionDragId,
      sectionTargetId: dragState.sectionTargetId,
      sectionTargetIndex: dragState.sectionTargetIndex,
      newSectionHover: dragState.newSectionHover,
      committing: dragState.committing
    },
    ...payload
  })
}

function aspectRatio(item) {
  const width = Math.max(item.width || 1, 1)
  const height = Math.max(item.height || 1, 1)
  return width / height
}

// Offsets that put tile glyphs 8px inside the contained picture's own corner.
function markerInset(item, width, height) {
  const scale = Math.min(width / Math.max(item.width || 1, 1), height / Math.max(item.height || 1, 1))
  const known = item.width && item.height
  const x = known ? (width - item.width * scale) / 2 : 0
  const y = known ? (height - item.height * scale) / 2 : 0
  return { right: `${x + 8}px`, bottom: `${y + 8}px` }
}

// One contact sheet: the column count comes from the real content width, the
// tiles share what is left after the 2px gutters, and the matte's own 2px
// padding gives equal outer gutters. A short last row keeps the same tile size.
const GRID_GAP_PX = TILE_GAP_PX

function buildRows(items, width) {
  const inner = Math.max(width - GRID_GAP_PX * 2, 1)
  const columns = tileColumns(inner, 'collection')
  const tile = Math.floor(tileWidth(inner, columns) * 100) / 100
  const rows = []
  for (let i = 0; i < items.length; i += columns) {
    rows.push({
      items: items.slice(i, i + columns).map((item) => ({ ...item, _layoutWidth: tile })),
      height: tile
    })
  }
  return rows
}

function getDraggedSourceItem() {
  if (!collection.value || !dragState.item) return null
  const sourceSection = (collection.value.sections || []).find((section) => section.id === dragState.item.fromSectionId)
  return (sourceSection?.items || []).find((item) => item.id === dragState.item.mediaId) || null
}

function getDisplayItemsForSection(section) {
  const items = [...(section.items || [])]
  if (!dragState.item || dragState.targetSectionId == null || dragState.targetIndex == null) {
    return items
  }

  // Filter out all dragged items (multi-drag or single)
  const dragIds = new Set(dragState.item.allMediaIds || [dragState.item.mediaId])
  const filtered = items.filter((item) => !dragIds.has(item.id))
  if (section.id !== dragState.targetSectionId) {
    return filtered
  }

  const sourceItem = getDraggedSourceItem()
  if (!sourceItem) return filtered

  let insertIndex = dragState.targetIndex
  if (section.id === dragState.item.fromSectionId) {
    // Adjust insert index for all dragged items that were before the target
    const removedBefore = items.filter((item, idx) => dragIds.has(item.id) && idx < insertIndex).length
    insertIndex -= removedBefore
  }

  const placeholder = {
    ...sourceItem,
    __placeholder: true,
    __placeholderKey: `placeholder-${section.id}-${dragState.item.mediaId}`,
    __sourceMediaId: sourceItem.id
  }
  filtered.splice(Math.max(0, Math.min(insertIndex, filtered.length)), 0, placeholder)
  return filtered
}

const visibleSections = computed(() => {
  if (!collection.value) return []
  return collection.value.sections || []
})

const displaySections = computed(() => {
  const sections = [...visibleSections.value]
  if (!dragState.sectionDragId || dragState.sectionTargetIndex == null) {
    return sections
  }
  const dragged = sections.find((section) => section.id === dragState.sectionDragId)
  if (!dragged) return sections
  const reordered = sections.filter((section) => section.id !== dragState.sectionDragId)
  const targetIndex = Math.max(0, Math.min(dragState.sectionTargetIndex, reordered.length))
  reordered.splice(targetIndex, 0, dragged)
  return reordered
})

const layoutRows = computed(() => {
  const map = {}
  for (const section of displaySections.value) {
    map[section.id] = buildRows(getDisplayItemsForSection(section), containerWidth.value)
  }
  return map
})

const draggedSectionIsDefault = computed(() => {
  if (!dragState.sectionDragId || !collection.value) return false
  const section = (collection.value.sections || []).find((s) => s.id === dragState.sectionDragId)
  return Boolean(section?.is_default)
})

const loneSection = computed(() => {
  if (isCompact.value) return null
  const sections = displaySections.value
  return sections.length === 1 && !sections[0].name ? sections[0] : null
})
// A phone collection with one section: that section's add is the collection's add.
const compactAddSection = computed(() => (isCompact.value && displaySections.value.length === 1 ? displaySections.value[0] : null))
// ...and while it is unnamed its band drops the rule and the fill.
const quietSection = computed(() => (compactAddSection.value && !compactAddSection.value.name ? compactAddSection.value : null))
function assetCountLabel(section) {
  const n = (section.items || []).length
  return `${n} ${n === 1 ? 'asset' : 'assets'}`
}

const totalAssetCount = computed(() => (collection.value?.sections || []).reduce((sum, section) => sum + (section.item_count || section.items.length || 0), 0))
const selectedMediaIds = computed(() => selectedItems.value.map(mediaIdOf).filter(Boolean))
const selectedPayloadItems = computed(() => selectedItems.value.map((item) => ({
  ...item,
  id: mediaIdOf(item),
})))
const slideshowItems = computed(() => (
  displaySections.value.flatMap((section) => (section.items || []).map((item) => ({
    ...item,
    section_id: section.id
  })))
))

let collectionLoadSequence = 0
// This instance's collection. KeepAlive caches one view per collection id, so
// read it once: following the live route made a hidden collection reload
// whatever :id the next screen had (a chat, a flow, another collection).
const ownCollectionId = Number(route.params.id)

async function loadCollection() {
  // Only show loading spinner on initial load, not on refreshes
  const isInitialLoad = !collection.value
  if (isInitialLoad) loading.value = true
  // Events, reconnects and route changes can overlap; only the latest read may land,
  // so a slow reply for the previous collection never replaces the one now open.
  const sequence = ++collectionLoadSequence
  try {
    const next = await getCollection(ownCollectionId)
    if (sequence !== collectionLoadSequence) return
    // A name being typed survives a refresh.
    const typingName = document.activeElement === collectionNameInputRef.value
      && editedName.value !== (collection.value?.name || '')
    collection.value = next
    if (!typingName) editedName.value = collection.value.name || ''
    for (const section of collection.value.sections || []) {
      if (sectionEditingId.value !== section.id) sectionNames[section.id] = section.name || ''
    }
    await pruneSelection(() => (next.sections || []).flatMap(section => (section.items || []).map(item => item.id)))
  } finally {
    if (sequence === collectionLoadSequence) loading.value = false
  }
}

// Width the tiles can actually use: the scroller minus its own padding. A hidden
// collection (slideshow open, KeepAlive) measures 0, so keep the last good width.
function measureWidth() {
  const el = scrollerRef.value
  if (!el || !el.clientWidth) return
  const style = getComputedStyle(el)
  const width = el.clientWidth - (parseFloat(style.paddingLeft) || 0) - (parseFloat(style.paddingRight) || 0)
  if (width > 0) containerWidth.value = width
}

function updateSectionMetrics(sectionId, el) {
  const rect = el?.getBoundingClientRect?.()
  if (!rect) return
  const width = Math.round(rect.width)
  const height = Math.round(rect.height)
  const previous = sectionMetrics[sectionId]
  if (previous?.width === width && previous?.height === height) return
  sectionMetrics[sectionId] = { width, height }
}

function getSectionResizeObserver() {
  if (sectionResizeObserver || typeof ResizeObserver === 'undefined') return sectionResizeObserver
  sectionResizeObserver = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const sectionId = sectionElementIds.get(entry.target)
      if (sectionId == null) continue
      updateSectionMetrics(sectionId, entry.target)
    }
  })
  return sectionResizeObserver
}

function getCenteredDotGridOffset(size) {
  const sectionSize = Math.max(Math.round(size || DOT_GRID_PITCH * 2), DOT_GRID_PITCH * 2)
  const intervalCount = Math.max(0, Math.floor((sectionSize - DOT_GRID_PITCH) / DOT_GRID_PITCH))
  const edgeMargin = (sectionSize - intervalCount * DOT_GRID_PITCH) / 2
  return edgeMargin - DOT_GRID_CENTER
}

function getPitStyle(sectionId) {
  const metrics = sectionMetrics[sectionId] || {}
  const offsetX = getCenteredDotGridOffset(metrics.width || containerWidth.value)
  const offsetY = getCenteredDotGridOffset(metrics.height || 240)

  return {
    backgroundImage: `radial-gradient(circle, ${resolvedTheme.value === 'light' ? 'rgba(0,0,0,0.14)' : 'rgba(255,255,255,0.14)'} 1px, transparent 1px)`,
    backgroundColor: resolvedTheme.value === 'light' ? 'rgba(255,255,255,0.98)' : 'rgba(255,255,255,0.06)',
    backgroundPosition: `${offsetX}px ${offsetY}px`,
    backgroundSize: `${DOT_GRID_PITCH}px ${DOT_GRID_PITCH}px`
  }
}

function stopAutoScroll() {
  autoScrollClientY = null
  if (autoScrollFrame != null) {
    cancelAnimationFrame(autoScrollFrame)
    autoScrollFrame = null
  }
}

function runAutoScroll() {
  autoScrollFrame = null
  const scroller = scrollerRef.value
  if (!scroller || autoScrollClientY == null) return

  const rect = scroller.getBoundingClientRect()
  const threshold = 96
  let delta = 0

  if (autoScrollClientY < rect.top + threshold) {
    const ratio = 1 - ((autoScrollClientY - rect.top) / threshold)
    delta = -Math.ceil(Math.max(6, ratio * 24))
  } else if (autoScrollClientY > rect.bottom - threshold) {
    const ratio = 1 - ((rect.bottom - autoScrollClientY) / threshold)
    delta = Math.ceil(Math.max(6, ratio * 24))
  }

  if (delta !== 0) {
    scroller.scrollTop += delta
    autoScrollFrame = requestAnimationFrame(runAutoScroll)
  }
}

function updateAutoScroll(event) {
  autoScrollClientY = event?.clientY ?? null
  if (autoScrollFrame == null && autoScrollClientY != null) {
    autoScrollFrame = requestAnimationFrame(runAutoScroll)
  }
}

async function loadSlideshowItem(item) {
  const assetId = assetIdOf(item)
  if (!assetId) return item
  if (slideshowItemCache.has(assetId)) {
    return slideshowItemCache.get(assetId)
  }

  try {
    const fullItem = await getAssetBrowserItem(assetId)
    slideshowItemCache.set(assetId, fullItem)
    return fullItem
  } catch (error) {
    console.error('Failed to load collection slideshow item:', error)
    return item
  }
}

function createCollectionSlideshowPageProvider(items) {
  return async (pageNumber, pageSize) => {
    const start = pageNumber * pageSize
    const pageItems = items.slice(start, start + pageSize)
    return Promise.all(pageItems.map(loadSlideshowItem))
  }
}

function openItemSlideshow(mediaId) {
  if (dragState.item || dragState.sectionDragId) return

  const items = slideshowItems.value
  const startIndex = items.findIndex((item) => item.id === mediaId)
  if (startIndex === -1) return

  enterSlideshow({
    totalCount: items.length,
    startIndex,
    pageProvider: createCollectionSlideshowPageProvider(items)
  })
}

function handleCheckboxClick(section, item, event) {
  if (event?.shiftKey && lastClickedItem.value) {
    handleMultiSelectClick(section, item, event)
    return
  }
  const wasSelected = selectedItemIds.value.includes(item.id)
  lastClickedAction.value = wasSelected ? 'deselect' : 'select'
  handleToggleSelection(item.id)
  lastClickedItem.value = { sectionId: section.id, itemId: item.id }
}

function handleItemClick(section, item, event) {
  // A finger has no modifier keys: while selecting, a tap always toggles.
  if (isCoarsePointer.value && multiSelectMode.value) {
    handleToggleSelection(item.id)
    return
  }
  const handled = handleMultiSelectClick(section, item, event)
  if (!handled) {
    openItemSlideshow(item.id)
  }
}

function handleItemContextMenu(section, item, event) {
  const ids = multiSelectMode.value && selectedItemIds.value.includes(item.id)
    ? [...selectedItemIds.value]
    : [item.id]
  const items = ids.length > 1 ? selectedItems.value : []
  const mediaIds = (items.length > 0 ? items : [item]).map(mediaIdOf).filter(Boolean)
  mediaContextMenu.show({
    event,
    assetId: assetIdOf(item),
    assetIds: ids,
    mediaId: mediaIdOf(item),
    mediaIds,
    selectedItems: items,
    fileHash: item.file_hash,
    inCollection: true,
    collectionSectionId: section.id,
    onSelect: selectedItemIds.value.includes(item.id) ? undefined : () => handleToggleSelection(item.id)
  })
}

function getSectionLabelWidth(section) {
  const text = (sectionEditingId.value === section.id ? sectionNames[section.id] : section.name) || ''
  const minWidth = 112
  const maxWidth = 288
  const estimatedWidth = 32 + (text.length * 8.25)
  const clampedWidth = Math.max(minWidth, Math.min(maxWidth, estimatedWidth))
  return `${clampedWidth}px`
}

async function saveCollectionName() {
  if (!collection.value) return
  isEditingCollectionName.value = false
  if ((editedName.value || '') === (collection.value.name || '')) return
  collection.value = await updateCollection(collection.value.id, { name: editedName.value })
}

function startCollectionNameEdit() {
  isEditingCollectionName.value = true
  nextTick(() => {
    collectionNameInputRef.value?.focus()
    collectionNameInputRef.value?.select?.()
  })
}

function cancelCollectionNameEdit() {
  editedName.value = collection.value?.name || ''
  isEditingCollectionName.value = false
}

function handleCollectionNameBlur() {
  saveCollectionName()
}

async function saveSection(section) {
  const nextName = sectionNames[section.id] || null
  const updated = await updateCollectionSection(section.id, { name: nextName })
  section.name = updated.name
  section.is_default = updated.is_default
  sectionEditingId.value = null
}

function startSectionEdit(section) {
  sectionEditingId.value = section.id
  nextTick(() => {
    const input = sectionInputRefs.get(section.id)
    input?.focus()
    input?.select?.()
  })
}

function cancelSectionEdit(section) {
  sectionNames[section.id] = section.name || ''
  sectionEditingId.value = null
}

async function deleteSection(section) {
  await deleteCollectionSection(section.id)
  await loadCollection()
}

async function deleteCurrentCollection() {
  if (!collection.value) return
  const id = collection.value.id
  try {
    await deleteCollection(id)
  } catch (err) {
    console.error('Failed to delete collection:', err)
    addToast('Failed to delete collection', 'error', 5000)
    return
  }
  router.push({ name: 'collections' })
  addToast('Deleted 1 collection', 'info', 5000, {
    label: 'Undo',
    onClick: async () => {
      try {
        await restoreCollection(id)
      } catch (err) {
        console.error('Failed to restore collection:', err)
        addToast('Failed to restore collection', 'error', 5000)
      }
    }
  })
}

function toggleCollectionMenu() {
  collectionMenuOpen.value = !collectionMenuOpen.value
}

async function handleCollectionMenuDeleteCollection() {
  collectionMenuOpen.value = false
  await deleteCurrentCollection()
}

useLightDismiss({
  isOpen: () => collectionMenuOpen.value,
  inside: () => [collectionMenuRef.value, collectionMenuButtonRef.value?.$el ?? collectionMenuButtonRef.value],
  close: () => { collectionMenuOpen.value = false },
})

function handleWindowKeydown(event) {
  if (event.defaultPrevented) return
  if (event.key === 'Escape' && collectionMenuOpen.value && isTopmostEscapeLayer(collectionMenuRef.value)) {
    consumeEscape(event)
    collectionMenuOpen.value = false
    return
  }
  if (slideshowState.active || hasEscapeLayer()) return
  // Escape during drag: cancel drag and revert
  if (event.key === 'Escape' && (dragState.item || dragState.sectionDragId)) {
    event.preventDefault()
    cancelAllDrags()
    return
  }

  // Let multi-select handle Escape and Cmd+A first
  if (multiSelectKeyboardHandler(event)) return

  if (event.key === 'Escape') {
    collectionMenuOpen.value = false
  }
}

useGlobalKeyboardShortcuts({ onKeydown: handleWindowKeydown })

// --- Multi-select action handlers ---

async function handleBulkRemoveFromCollection() {
  if (!collection.value || selectedItemIds.value.length === 0) return
  const ids = [...selectedItemIds.value]
  selectNone()
  await bulkRemoveFromCollection(collection.value.id, ids)
  await loadCollection()
}

async function handleMoveToSection(sectionId) {
  if (!collection.value || selectedItemIds.value.length === 0) return
  const ids = [...selectedItemIds.value]
  selectNone()
  await bulkMoveCollectionItems(collection.value.id, ids, sectionId)
  await loadCollection()
}

async function handleMoveToNewSection() {
  if (!collection.value || selectedItemIds.value.length === 0) return
  const ids = [...selectedItemIds.value]
  const created = await createCollectionSection(collection.value.id, '')
  selectNone()
  await bulkMoveCollectionItems(collection.value.id, ids, created.id)
  await loadCollection()
}

async function handleCreateSectionFromSelection() {
  await handleMoveToNewSection()
}

async function handleToggleMarker({ markerId, add }) {
  if (selectedItemIds.value.length === 0) return
  await bulkMarkerOperation(selectedItemIds.value, markerId, add)
}


function handleCollectionsAdded() {
  showCollectionPicker.value = false
}

async function handleBulkMoveToTrash({ permanent = false } = {}) {
  if (selectedItemIds.value.length === 0) return
  const ids = [...selectedItemIds.value]
  try {
    await removeAssets(ids, permanent)
    selectNone()
    await loadCollection()
  } catch {
    addToast('Could not move assets to Trash', 'error')
  }
}

function handleExport() {
  showExportModal.value = true
}

function onItemDragStart(section, item, event) {
  if (!event.dataTransfer) return


  // Determine if this is a multi-drag
  const isMultiDrag = multiSelectMode.value && selectedItemIds.value.includes(item.id) && selectedItemIds.value.length > 1
  const allDragIds = isMultiDrag ? [...selectedItemIds.value] : null
  const mediaId = mediaIdOf(item)
  const allMediaIds = isMultiDrag ? selectedMediaIds.value : null

  dragState.item = { mediaId: item.id, fromSectionId: section.id, allMediaIds: allDragIds }
  // Collection tiles reorder within the collection ('move') but can also be dropped on
  // sidebar tool tabs, which need 'copy' available for the shift = add cursor.
  event.dataTransfer.effectAllowed = 'copyMove'
  if (mediaId) event.dataTransfer.setData('application/x-media-id', String(mediaId))
  event.dataTransfer.setData('application/x-collection-drag', JSON.stringify({
    mediaId: item.id,
    fromSectionId: section.id,
    allMediaIds: allDragIds
  }))
  if (allMediaIds) {
    event.dataTransfer.setData('application/x-media-ids', JSON.stringify(allMediaIds))
  }
  event.dataTransfer.setData('application/x-stimma-assets', JSON.stringify({
    items: (isMultiDrag ? selectedItems.value : [item]).map((entry) => ({
      asset_id: assetIdOf(entry),
      revision_id: entry.revision_id ?? null,
      media_id: mediaIdOf(entry),
    })),
  }))
  if (item?.file_hash) {
    event.dataTransfer.setData('application/x-file-hash', item.file_hash)
  }

  const thumbnailIdentifier = item?.file_hash || item?.id
  if (!thumbnailIdentifier) return

  const thumbnailUrl = getThumbnailUrl(thumbnailIdentifier, 128)
  const fileFormat = item.file_format || ''
  const itemIsVideo = !!(item.file_format && ['mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'].includes(item.file_format))
  logCollectionDnD('item-dragstart', {
    mediaId: item.id,
    fromSectionId: section.id,
    fileHash: item.file_hash ?? null,
    multiDrag: isMultiDrag,
    allMediaIds: allDragIds
  })
  if (mediaId) createDragPreview(event, thumbnailUrl, mediaId, fileFormat, itemIsVideo, allMediaIds)
}

function getDraggedCollectionPayload(event) {
  try {
    const raw = event?.dataTransfer?.getData('application/x-collection-drag')
    if (raw) {
      const parsed = JSON.parse(raw)
      if (parsed?.mediaId != null && parsed?.fromSectionId != null) {
        return {
          mediaId: Number(parsed.mediaId),
          fromSectionId: Number(parsed.fromSectionId),
          allMediaIds: parsed.allMediaIds || null
        }
      }
    }
  } catch {
  }

  if (dragState.item?.mediaId != null && dragState.item?.fromSectionId != null) {
    return {
      mediaId: Number(dragState.item.mediaId),
      fromSectionId: Number(dragState.item.fromSectionId),
      allMediaIds: dragState.item.allMediaIds || null
    }
  }

  return null
}

function resetItemDragState() {
  dragState.item = null
  dragState.targetSectionId = null
  dragState.targetIndex = null
  dragState.targetSide = null
  dragState.newSectionHover = false
  dragState.removeFromCollectionHover = false
  lastEnteredItemId = null
  itemEntryEdge = null
  lastReflowPointer = null
  handleDragPreviewEnd()
}

function resetSectionDragState() {
  const scrollTarget = scrollToSectionAfterDrop
  scrollToSectionAfterDrop = null
  dragState.sectionDragId = null
  dragState.sectionTargetId = null
  dragState.sectionTargetIndex = null
  dragState.deleteSectionHover = false
  dragState.explodeSectionHover = false
  lastSectionReflowPointer = null
  lastSectionPointerY = null
  sectionDragCollapsed.value = false
  cleanupSectionDragPreview()
  if (scrollTarget) {
    nextTick(() => {
      const el = sectionRefs.get(scrollTarget)
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    })
  }
}

function cancelAllDrags() {
  stopAutoScroll()
  if (pendingItemDragCleanup) {
    clearTimeout(pendingItemDragCleanup)
    pendingItemDragCleanup = null
  }
  if (pendingSectionFallbackCommit) {
    clearTimeout(pendingSectionFallbackCommit)
    pendingSectionFallbackCommit = null
  }
  if (dragState.item && !dragState.committing) {
    logCollectionDnD('drag-cancelled')
    resetItemDragState()
  }
  if (dragState.sectionDragId && !dragState.committing) {
    logCollectionDnD('section-drag-cancelled')
    resetSectionDragState()
  }
}

function onItemDragEnd() {
  logCollectionDnD('item-dragend')
  stopAutoScroll()

  if (pendingItemDragCleanup) {
    clearTimeout(pendingItemDragCleanup)
    pendingItemDragCleanup = null
  }

  // Always reset drag state after a short delay.
  // For successful drops, finalizeItemDrop already resets state synchronously
  // in its try block and again in finally, so this is a no-op.
  // For aborts (no drop event), this is the only cleanup path.
  pendingItemDragCleanup = setTimeout(() => {
    pendingItemDragCleanup = null
    logCollectionDnD('item-dragend-cleanup')
    resetItemDragState()
  }, 100)
}

function onSectionDragStart(section, event) {
  if (event.target?.closest?.('input, button, [data-collection-item="true"]')) {
    event.preventDefault()
    return
  }

  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('text/plain', String(section.id))
  createSectionDragPreview(event, section.name || '', resolvedTheme.value === 'light' ? 'light' : 'dark')
  dragState.sectionDragId = section.id
  dragState.sectionTargetId = section.id
  dragState.sectionTargetIndex = null
  // Defer visual collapse so the browser captures the drag image before layout shifts
  requestAnimationFrame(() => {
    sectionDragCollapsed.value = true
  })
}

function onSectionDragEnd() {
  stopAutoScroll()

  if (pendingSectionFallbackCommit) {
    clearTimeout(pendingSectionFallbackCommit)
    pendingSectionFallbackCommit = null
  }

  pendingSectionFallbackCommit = setTimeout(async () => {
    pendingSectionFallbackCommit = null
    if (dragState.sectionDragId && dragState.sectionTargetIndex != null) {
      logCollectionDnD('section-dragend-fallback-commit')
      await commitSectionDrop()
    } else {
      logCollectionDnD('section-dragend-cleanup')
    }
    resetSectionDragState()
  }, 100)
}

function setSectionInputRef(sectionId, el) {
  if (el) {
    sectionInputRefs.set(sectionId, el)
  } else {
    sectionInputRefs.delete(sectionId)
  }
}

function setSectionRef(sectionId, el) {
  const previous = sectionRefs.get(sectionId)
  if (previous && previous !== el) {
    getSectionResizeObserver()?.unobserve(previous)
  }

  if (el) {
    sectionRefs.set(sectionId, el)
    sectionElementIds.set(el, sectionId)
    updateSectionMetrics(sectionId, el)
    getSectionResizeObserver()?.observe(el)
  } else {
    sectionRefs.delete(sectionId)
    delete sectionMetrics[sectionId]
  }
}

function setTileRef(sectionId, item, el) {
  if (item?.__placeholder) return
  let sectionMap = tileRefs.get(sectionId)
  if (!sectionMap) {
    sectionMap = new Map()
    tileRefs.set(sectionId, sectionMap)
  }
  if (el) {
    sectionMap.set(item.id, el)
  } else {
    sectionMap.delete(item.id)
    if (sectionMap.size === 0) {
      tileRefs.delete(sectionId)
    }
  }
}

function getPointerTargetIndex(section, event) {
  const items = section.items || []
  if (items.length === 0) return 0

  const sectionMap = tileRefs.get(section.id)
  if (!sectionMap || sectionMap.size === 0) return items.length

  const positioned = items
    .map((item, index) => {
      const el = sectionMap.get(item.id)
      if (!el) return null
      const rect = el.getBoundingClientRect()
      return {
        id: item.id,
        index,
        top: rect.top,
        left: rect.left,
        right: rect.right,
        bottom: rect.bottom,
        centerX: rect.left + (rect.width / 2),
        centerY: rect.top + (rect.height / 2)
      }
    })
    .filter(Boolean)

  if (positioned.length === 0) return items.length

  const pointerY = event.clientY
  const pointerX = event.clientX
  const rowTolerance = 24
  const rows = []

  for (const tile of positioned.sort((a, b) => (a.top - b.top) || (a.left - b.left))) {
    const lastRow = rows[rows.length - 1]
    if (!lastRow || Math.abs(lastRow.centerY - tile.centerY) > rowTolerance) {
      rows.push({ centerY: tile.centerY, tiles: [tile] })
    } else {
      lastRow.tiles.push(tile)
      lastRow.centerY = lastRow.tiles.reduce((sum, entry) => sum + entry.centerY, 0) / lastRow.tiles.length
    }
  }

  let targetRow = rows[0]
  let bestDistance = Math.abs(pointerY - rows[0].centerY)
  for (const row of rows.slice(1)) {
    const distance = Math.abs(pointerY - row.centerY)
    if (distance < bestDistance) {
      bestDistance = distance
      targetRow = row
    }
  }

  const rowTiles = [...targetRow.tiles].sort((a, b) => a.left - b.left)
  for (const tile of rowTiles) {
    if (pointerX < tile.centerX) return tile.index
  }

  const lastTile = rowTiles[rowTiles.length - 1]
  return lastTile.index + 1
}

function updateSectionTarget(event) {
  if (!dragState.sectionDragId) return

  const sections = visibleSections.value.filter((entry) => entry.id !== dragState.sectionDragId)
  if (sections.length === 0) return

  const pointerY = event.clientY
  const movingUp = lastSectionPointerY != null ? pointerY < lastSectionPointerY : false
  lastSectionPointerY = pointerY
  let insertIndex = sections.length

  for (let index = 0; index < sections.length; index += 1) {
    const sectionEl = sectionRefs.get(sections[index].id)
    const rect = sectionEl?.getBoundingClientRect?.()
    if (!rect) continue
    // 25% threshold in the direction of movement:
    // moving down → enter from top, swap at 25% from top
    // moving up → enter from bottom, swap at 25% from bottom (75% from top)
    const threshold = movingUp
      ? rect.top + rect.height * 0.75
      : rect.top + rect.height * 0.25
    if (pointerY < threshold) {
      insertIndex = index
      break
    }
  }

  if (dragState.sectionTargetIndex !== insertIndex) {
    // Displacement hysteresis for sections
    if (lastSectionReflowPointer != null) {
      const dy = pointerY - lastSectionReflowPointer.y
      if (dy * dy < HYSTERESIS_DISTANCE * HYSTERESIS_DISTANCE) {
        return
      }
    }
    dragState.sectionTargetIndex = insertIndex
    dragState.sectionTargetId = sections[Math.min(insertIndex, sections.length - 1)]?.id ?? null
    lastSectionReflowPointer = { x: event.clientX, y: pointerY }
  }
}

function handleSectionHeaderDragOver(section, event) {
  updateSectionTarget(event)
}

function handleSectionContainerDragOver(section, event) {
  if (dragState.sectionDragId) {
    updateAutoScroll(event)
    updateSectionTarget(event)
    return
  }
  handleSectionDragOver(section, section.items.length, event)
}

async function commitSectionDrop() {
  if (dragState.committing) return
  if (!dragState.sectionDragId || !collection.value) return
  if (dragState.sectionTargetIndex == null) return
  if (pendingSectionFallbackCommit) {
    clearTimeout(pendingSectionFallbackCommit)
    pendingSectionFallbackCommit = null
  }
  const droppedSectionId = dragState.sectionDragId
  const ordered = displaySections.value.map((entry) => entry.id).filter((id) => id !== droppedSectionId)
  const index = Math.max(0, Math.min(dragState.sectionTargetIndex, ordered.length))
  ordered.splice(index, 0, droppedSectionId)
  applyLocalSectionReorder(ordered)
  dragState.sectionDragId = null
  dragState.sectionTargetId = null
  dragState.sectionTargetIndex = null
  scrollToSectionAfterDrop = droppedSectionId
  try {
    await reorderCollectionSections(collection.value.id, ordered)
  } catch (error) {
    await loadCollection()
    throw error
  }
}

async function handleSectionContainerDrop(section, event) {
  if (dragState.sectionDragId) {
    stopAutoScroll()
    await commitSectionDrop()
    return
  }

  const payload = getDraggedCollectionPayload(event)
  if (!payload) return
  await commitDrop(payload, section, section.items.length)
}

function handleSectionDragOver(section, targetIndex, event) {
  if (!dragState.item) return
  setDragTarget(section.id, targetIndex, event?.clientX, event?.clientY)
  dragState.targetSide = 'after'
}

function handleSectionBodyDragOver(section, event) {
  if (dragState.sectionDragId) {
    updateAutoScroll(event)
    updateSectionTarget(event)
    return
  }
  if (!dragState.item) return
  updateAutoScroll(event)
  const target = event.target
  if (target?.closest?.('[data-collection-item="true"]')) return
  // Pointer is in empty space between items — reset item entry tracking
  lastEnteredItemId = null
  itemEntryEdge = null
  setDragTarget(section.id, getPointerTargetIndex(section, event), event.clientX, event.clientY)
  dragState.targetSide = 'after'
}

function handleItemOrPlaceholderDragOver(section, item, event) {
  if (item.__placeholder) {
    // Pointer is over the drop-preview placeholder — the current target is
    // already correct (it placed the placeholder here). Just keep auto-scroll
    // running and clear entry tracking so moving off the placeholder onto a
    // real item gets fresh edge detection.
    updateAutoScroll(event)
    lastEnteredItemId = null
    itemEntryEdge = null
    return
  }
  handleItemDragOver(section, item, event)
}

function handleItemOrPlaceholderDrop(section, item, event) {
  if (item.__placeholder) {
    // Delegate to section body drop — placeholder shouldn't eat the drop event
    commitSectionBodyDrop(section, event)
    return
  }
  commitItemDrop(section, item, event)
}

function setDragTarget(sectionId, index, pointerX, pointerY) {
  if (dragState.targetSectionId === sectionId && dragState.targetIndex === index) {
    return false
  }

  // Displacement-based hysteresis: require actual pointer travel after a
  // reflow before allowing another. This prevents oscillation when items
  // shift under a stationary pointer (different-sized items reflowing).
  // Section changes bypass hysteresis so cross-section drags feel snappy.
  const sectionChanged = dragState.targetSectionId !== sectionId
  if (!sectionChanged && lastReflowPointer != null && pointerX != null && pointerY != null) {
    const dx = pointerX - lastReflowPointer.x
    const dy = pointerY - lastReflowPointer.y
    if (dx * dx + dy * dy < HYSTERESIS_DISTANCE * HYSTERESIS_DISTANCE) {
      return false
    }
  }

  dragState.targetSectionId = sectionId
  dragState.targetIndex = index
  if (pointerX != null && pointerY != null) {
    lastReflowPointer = { x: pointerX, y: pointerY }
  }
  return true
}

// After a target change triggers a reflow that changes row heights, adjust
// scrollTop so the anchor element's nearest Y edge stays at the same screen
// position. The cursor is the origin -- the layout reforms around it.
function compensateScrollAfterReflow(anchorEl, anchorEdge, anchorY) {
  nextTick(() => {
    const newRect = anchorEl.getBoundingClientRect()
    const newAnchorY = anchorEdge === 'top' ? newRect.top : newRect.bottom
    const delta = newAnchorY - anchorY
    if (Math.abs(delta) > 0.5 && scrollerRef.value) {
      scrollerRef.value.scrollTop += delta
    }
  })
}

function handleItemDragOver(section, item, event) {
  if (!dragState.item) return
  updateAutoScroll(event)

  const el = event.currentTarget
  const rect = el.getBoundingClientRect()
  const pointerX = event.clientX
  const pointerY = event.clientY

  // Track entry edge when the pointer enters a new item's bounds.
  // The entry edge determines which 25% threshold to check.
  if (lastEnteredItemId !== item.id) {
    lastEnteredItemId = item.id
    const fromLeft = pointerX - rect.left
    const fromRight = rect.right - pointerX
    itemEntryEdge = fromLeft <= fromRight ? 'left' : 'right'
  }

  const sectionItems = section.items || []
  const rawIndex = sectionItems.findIndex((entry) => entry.id === item.id)

  // 25% penetration from entry edge triggers the nudge.
  // Enter from left (moving right) → item kicks left → insert AFTER.
  // Enter from right (moving left) → item kicks right → insert BEFORE.
  const threshold = rect.width * ITEM_THRESHOLD
  let changed = false
  if (itemEntryEdge === 'left') {
    if (pointerX >= rect.left + threshold) {
      changed = setDragTarget(section.id, rawIndex + 1, pointerX, pointerY)
      dragState.targetSide = 'after'
    }
  } else {
    if (pointerX <= rect.right - threshold) {
      changed = setDragTarget(section.id, rawIndex, pointerX, pointerY)
      dragState.targetSide = 'before'
    }
  }

  // When the target changes, row heights may reflow. Anchor the nearest Y
  // edge of this item so the layout reforms around the cursor position.
  if (changed) {
    const distToTop = Math.abs(pointerY - rect.top)
    const distToBottom = Math.abs(pointerY - rect.bottom)
    const anchorEdge = distToTop <= distToBottom ? 'top' : 'bottom'
    const anchorY = anchorEdge === 'top' ? rect.top : rect.bottom
    compensateScrollAfterReflow(el, anchorEdge, anchorY)
  }
}

async function commitItemDrop(section, item, event) {
  if (dragState.committing) return
  stopAutoScroll()
  const payload = getDraggedCollectionPayload(event)
  if (!payload) return
  logCollectionDnD('item-drop', {
    payload,
    sectionId: section.id,
    itemId: item.id
  })
  // Use the last settled target from dragover (threshold + hysteresis already applied)
  const targetSectionId = dragState.targetSectionId ?? section.id
  const targetIndex = dragState.targetIndex ?? 0
  await finalizeItemDrop(payload, targetSectionId, targetIndex)
}

async function commitSectionBodyDrop(section, event) {
  if (dragState.sectionDragId) {
    stopAutoScroll()
    await commitSectionDrop()
    return
  }
  if (dragState.committing) return
  stopAutoScroll()
  const payload = getDraggedCollectionPayload(event)
  if (!payload) return
  const target = event.target
  if (target?.closest?.('[data-collection-item="true"]')) return
  const targetIndex = getPointerTargetIndex(section, event)
  logCollectionDnD('section-body-drop', {
    payload,
    sectionId: section.id,
    targetIndex
  })
  await commitDrop(payload, section, targetIndex)
}

async function commitDrop(payload, section, targetIndex) {
  if (dragState.committing) return
  dragState.targetSectionId = section.id
  dragState.targetIndex = targetIndex
  logCollectionDnD('commit-drop', {
    payload,
    sectionId: section.id,
    targetIndex
  })
  await finalizeItemDrop(payload, section.id, targetIndex)
}

async function finalizeItemDrop(payload, targetSectionId, rawTargetIndex) {
  if (dragState.committing) return
  if (!collection.value || !payload || targetSectionId == null || rawTargetIndex == null) return
  const item = { ...payload }
  dragState.committing = true

  // Adjust index for same-section moves: targetIndex was computed against
  // the original items array (including the dragged item). After removing
  // the dragged item, indices shift down by 1 if the item was before the target.
  let targetIndex = rawTargetIndex
  if (item.fromSectionId === targetSectionId) {
    const section = collection.value.sections.find((s) => s.id === item.fromSectionId)
    if (section) {
      const originalIndex = (section.items || []).findIndex((i) => i.id === item.mediaId)
      if (originalIndex !== -1 && originalIndex < rawTargetIndex) {
        targetIndex = rawTargetIndex - 1
      }
    }
  }

  try {
    logCollectionDnD('finalize-drop-start', {
      payload: item,
      targetSectionId,
      rawTargetIndex,
      targetIndex
    })
    if (pendingItemDragCleanup) {
      clearTimeout(pendingItemDragCleanup)
      pendingItemDragCleanup = null
    }
    const isMultiDrag = item.allMediaIds && item.allMediaIds.length > 1
    if (!isMultiDrag) {
      applyLocalItemMove(item.mediaId, item.fromSectionId, targetSectionId, targetIndex)
    }
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.newSectionHover = false
    dragState.removeFromCollectionHover = false
    await nextTick()
    handleDragPreviewEnd()
    if (isMultiDrag) {
      await bulkMoveCollectionItems(collection.value.id, item.allMediaIds, targetSectionId)
      selectNone()
      await loadCollection()
    } else {
      await moveCollectionItem(
        collection.value.id,
        item.mediaId,
        item.fromSectionId,
        targetSectionId,
        targetIndex
      )
    }
    logCollectionDnD('finalize-drop-success', {
      payload: item,
      targetSectionId,
      targetIndex
    })
  } catch (error) {
    logCollectionDnD('finalize-drop-error', {
      payload: item,
      targetSectionId,
      targetIndex,
      error: error?.message || String(error)
    })
    await loadCollection()
    handleDragPreviewEnd()
    throw error
  } finally {
    dragState.committing = false
    // Safety net: ensure all item drag state is fully cleared
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.newSectionHover = false
    dragState.removeFromCollectionHover = false
  }
}

function handleNewSectionDragLeave(event) {
  const nextTarget = event.relatedTarget
  if (nextTarget && event.currentTarget?.contains?.(nextTarget)) return
  dragState.newSectionHover = false
  stopAutoScroll()
}

function handleNewSectionDragOver(event) {
  dragState.newSectionHover = true
  updateAutoScroll(event)
}

function handleRemoveFromCollectionDragLeave(event) {
  const nextTarget = event.relatedTarget
  if (nextTarget && event.currentTarget?.contains?.(nextTarget)) return
  dragState.removeFromCollectionHover = false
}

function handleRemoveFromCollectionDragOver(event) {
  dragState.removeFromCollectionHover = true
}

async function removeFromCollectionDrop(event) {
  if (dragState.committing) return
  const payload = getDraggedCollectionPayload(event)
  if (!payload || !collection.value) return
  dragState.committing = true
  try {
    if (pendingItemDragCleanup) {
      clearTimeout(pendingItemDragCleanup)
      pendingItemDragCleanup = null
    }
    const isMultiDrag = payload.allMediaIds && payload.allMediaIds.length > 1
    if (isMultiDrag) {
      await bulkRemoveFromCollection(collection.value.id, payload.allMediaIds)
      selectNone()
    } else {
      await removeMediaFromCollectionSection(payload.fromSectionId, payload.mediaId)
    }
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.removeFromCollectionHover = false
    handleDragPreviewEnd()
    await loadCollection()
  } catch (error) {
    await loadCollection()
    handleDragPreviewEnd()
    throw error
  } finally {
    dragState.committing = false
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.removeFromCollectionHover = false
  }
}

function handleDeleteSectionDragLeave(event) {
  const nextTarget = event.relatedTarget
  if (nextTarget && event.currentTarget?.contains?.(nextTarget)) return
  dragState.deleteSectionHover = false
}

function handleExplodeSectionDragLeave(event) {
  const nextTarget = event.relatedTarget
  if (nextTarget && event.currentTarget?.contains?.(nextTarget)) return
  dragState.explodeSectionHover = false
}

async function deleteSectionDrop() {
  if (!collection.value || !dragState.sectionDragId) return
  const sectionId = dragState.sectionDragId
  const section = (collection.value.sections || []).find((s) => s.id === sectionId)
  if (!section) {
    resetSectionDragState()
    return
  }
  try {
    await deleteCollectionSection(sectionId)
  } finally {
    resetSectionDragState()
    await loadCollection()
  }
}

async function explodeSectionDrop() {
  if (!collection.value || !dragState.sectionDragId) return
  const sectionId = dragState.sectionDragId
  const section = (collection.value.sections || []).find((s) => s.id === sectionId)
  if (!section || section.is_default) {
    resetSectionDragState()
    return
  }
  const defaultSection = (collection.value.sections || []).find((entry) => entry.is_default)
  if (!defaultSection) {
    resetSectionDragState()
    return
  }
  const items = [...(section.items || [])]
  try {
    if (items.length > 0) {
      // Bulk-move auto-deletes the empty source section via _delete_section_if_empty.
      await bulkMoveCollectionItems(collection.value.id, items.map((item) => item.id), defaultSection.id)
    } else {
      await deleteCollectionSection(sectionId)
    }
  } finally {
    resetSectionDragState()
    await loadCollection()
  }
}

function syncSectionCounts() {
  if (!collection.value?.sections) return
  for (const section of collection.value.sections) {
    section.item_count = section.items?.length || 0
  }
}

function applyLocalItemMove(mediaId, fromSectionId, toSectionId, targetIndex) {
  if (!collection.value?.sections) return
  const sourceSection = collection.value.sections.find((section) => section.id === fromSectionId)
  const targetSection = collection.value.sections.find((section) => section.id === toSectionId)
  if (!sourceSection || !targetSection) return

  const sourceItems = [...(sourceSection.items || [])]
  const sourceIndex = sourceItems.findIndex((item) => item.id === mediaId)
  if (sourceIndex === -1) return

  const [movedItem] = sourceItems.splice(sourceIndex, 1)
  sourceSection.items = sourceItems

  const targetItemsBase = sourceSection.id === targetSection.id
    ? sourceItems
    : [...(targetSection.items || [])]
  const targetItems = targetItemsBase.filter((item) => item.id !== mediaId)
  const clampedIndex = Math.max(0, Math.min(targetIndex, targetItems.length))
  targetItems.splice(clampedIndex, 0, movedItem)
  targetSection.items = targetItems

  if (fromSectionId !== toSectionId && !sourceSection.is_default && sourceSection.items.length === 0) {
    collection.value.sections = collection.value.sections.filter((section) => section.id !== fromSectionId)
  }

  syncSectionCounts()
  collection.value = {
    ...collection.value,
    sections: [...collection.value.sections]
  }
}

function insertLocalSection(section) {
  if (!collection.value?.sections) return
  collection.value = {
    ...collection.value,
    sections: [...collection.value.sections, { ...section, items: [], item_count: 0 }]
  }
}

function applyLocalSectionReorder(orderedIds) {
  if (!collection.value?.sections) return
  const sectionMap = new Map(collection.value.sections.map((section) => [section.id, section]))
  const reordered = orderedIds
    .map((id) => sectionMap.get(id))
    .filter(Boolean)

  if (reordered.length !== collection.value.sections.length) return

  collection.value = {
    ...collection.value,
    sections: reordered
  }
}

async function createSectionFromDrop(event) {
  if (dragState.committing) return
  const payload = getDraggedCollectionPayload(event)
  if (!payload || !collection.value) return
  dragState.committing = true
  const item = { ...payload }
  try {
    logCollectionDnD('create-section-drop-start', { payload: item })
    if (pendingItemDragCleanup) {
      clearTimeout(pendingItemDragCleanup)
      pendingItemDragCleanup = null
    }
    const createdSection = await createCollectionSection(collection.value.id, '')
    const isMultiDrag = item.allMediaIds && item.allMediaIds.length > 1
    if (isMultiDrag) {
      await bulkMoveCollectionItems(collection.value.id, item.allMediaIds, createdSection.id)
      selectNone()
    } else {
      insertLocalSection(createdSection)
      await moveCollectionItem(collection.value.id, item.mediaId, item.fromSectionId, createdSection.id, 0)
      applyLocalItemMove(item.mediaId, item.fromSectionId, createdSection.id, 0)
    }
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.newSectionHover = false
    dragState.removeFromCollectionHover = false
    handleDragPreviewEnd()
    if (isMultiDrag) {
      await loadCollection()
    }
    logCollectionDnD('create-section-drop-success', {
      payload: item,
      newSectionId: createdSection.id
    })
    await nextTick()
    const input = sectionInputRefs.get(createdSection.id)
    if (input) {
      input.focus()
      input.select?.()
    }
  } catch (error) {
    logCollectionDnD('create-section-drop-error', {
      payload: item,
      error: error?.message || String(error)
    })
    await loadCollection()
    handleDragPreviewEnd()
    throw error
  } finally {
    dragState.committing = false
    dragState.item = null
    dragState.targetSectionId = null
    dragState.targetIndex = null
    dragState.targetSide = null
    dragState.newSectionHover = false
    dragState.removeFromCollectionHover = false
  }
}

const unsubCollectionChanged = on('collection_items_changed', (data) => {
  if (data.collection_id === collection.value?.id) loadCollection()
})

// Renames, section create/rename/delete/reorder: the backend broadcasts the
// whole collection. Anyone can cause these while this view is open, including an
// assistant over MCP, so the open collection must follow.
const unsubCollectionUpdated = on('collection_updated', (data) => {
  if (data?.collection?.id === collection.value?.id) loadCollection()
})

const unsubMediaUpdated = on('assets_updated', (data) => {
  const { asset_ids, fields } = data
  if (!collection.value || !asset_ids?.length) return
  if (
    !fields.includes('markers') &&
    !fields.includes('tags') &&
    !fields.includes('source_visibility')
  ) return
  loadCollection()
})

// Changes made while the socket was down were never broadcast to this view.
// The collection stays on screen while it refreshes; a failed refresh keeps it.
// A cached, inactive collection defers its refresh until it is shown again.
let collectionVisible = true
let collectionStale = false
const unsubReconnected = on('websocket_reconnected', () => {
  if (!collection.value) return undefined
  if (!collectionVisible) { collectionStale = true; return undefined }
  return loadCollection()
})
const assetLifecycleUnsubscribers = ['assets_trashed', 'asset_trashed', 'assets_restored', 'asset_restored'].map(event => on(event, () => {
  if (!collectionVisible) { collectionStale = true; return }
  void loadCollection().catch(() => {})
}))
// A new version, or edits saved on leaving the editor: the item keeps its place
// but shows another picture.
const unsubRevisionChanged = on('asset_current_revision_changed', (data) => {
  const assetId = Number(data?.asset_id)
  slideshowItemCache.delete(assetId)
  const shown = collection.value?.sections?.some(section => section.items?.some(item => assetIdOf(item) === assetId))
  // A first read under way may have started before the change.
  if (!shown && !loading.value) return
  if (!collectionVisible) { collectionStale = true; return }
  void loadCollection().catch(() => {})
})
onActivated(() => {
  collectionVisible = true
  if (collectionStale) { collectionStale = false; void loadCollection().catch(() => {}) }
})
onDeactivated(() => { collectionVisible = false })

onMounted(async () => {
  await loadCollection()
  markersData.value = await getMarkers()
  measureWidth()
  window.addEventListener('resize', measureWidth)
  await nextTick()
  measureWidth()
  if (typeof ResizeObserver !== 'undefined' && scrollerRef.value) {
    scrollerResizeObserver = new ResizeObserver(measureWidth)
    scrollerResizeObserver.observe(scrollerRef.value)
  }
})

onUnmounted(() => {
  unsubCollectionChanged()
  unsubCollectionUpdated()
  unsubMediaUpdated()
  unsubReconnected()
  unsubRevisionChanged()
  assetLifecycleUnsubscribers.forEach(unsubscribe => unsubscribe())
  stopAutoScroll()
  if (pendingSectionFallbackCommit) {
    clearTimeout(pendingSectionFallbackCommit)
    pendingSectionFallbackCommit = null
  }
  if (pendingItemDragCleanup) {
    clearTimeout(pendingItemDragCleanup)
    pendingItemDragCleanup = null
  }
  sectionResizeObserver?.disconnect()
  scrollerResizeObserver?.disconnect()
  window.removeEventListener('resize', measureWidth)
})

const { isCompact, isCoarsePointer } = useViewport()
const renameOpen = ref(false)
async function renameCollection(name) {
  if (!collection.value) return
  editedName.value = name
  try { collection.value = await updateCollection(collection.value.id, { name }) }
  catch { addToast('Could not rename the collection', 'error') }
}
// Arriving with ?rename=1 (row menu → Rename): compact opens the sheet,
// desktop starts the inline edit. The flag is consumed once.
watch([() => route.query.rename, () => collection.value?.id], ([flag, id]) => {
  if (flag !== '1' || !id) return
  router.replace({ query: { ...route.query, rename: undefined } })
  if (isCompact.value) renameOpen.value = true
  else startCollectionNameEdit()
}, { immediate: true })
const moveProjectOpen = ref(false)
const addAssetsSection = ref(null)
const addingAssets = ref(false)
const moveEntityToProject = useEntityMove()
async function moveCollectionToProject(projectId) {
  const updated = await moveEntityToProject('collection', collection.value.id, projectId)
  if (!updated) return
  collection.value = updated
  moveProjectOpen.value = false
}
async function addSectionAssets(assetIds) {
  if (addingAssets.value || addAssetsSection.value === null) return
  addingAssets.value = true
  try {
    await addToCollection(collection.value.id, assetIds, addAssetsSection.value)
    addAssetsSection.value = null
    await loadCollection()
  } catch { addToast('Could not add assets to the section', 'error') }
  finally { addingAssets.value = false }
}
function updateCompactHeader() {
  if (route.name !== 'collection-detail' || String(route.params.id) !== String(collection.value?.id)) return
  setCompactTitle(collection.value?.name || 'Name this collection…', '', () => { renameOpen.value = true })
  setCompactMenu([
    { label: 'Open', run: () => { scrollerRef.value?.scrollTo({ top: 0 }) } },
    { label: 'Rename', run: () => { renameOpen.value = true } },
    { label: 'Move to project', run: () => { moveProjectOpen.value = true } },
    { label: 'Delete', destructive: true, run: handleCollectionMenuDeleteCollection },
  ])
}
watch([() => collection.value?.id, () => collection.value?.name], updateCompactHeader, { immediate: true })
onActivated(updateCompactHeader)
</script>

<style scoped>
[data-collection-item="true"] {
  transition:
    transform 180ms cubic-bezier(0.2, 0.8, 0.2, 1),
    opacity 180ms ease,
    filter 180ms ease;
  will-change: transform;
}

.fade-enter-active,
.fade-leave-active {
  transition: opacity 150ms ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
}
</style>
