<template>
  <div
    ref="overlay"
    data-escape-layer
    data-slideshow
    tabindex="-1"
    class="outline-none [&_img]:[-webkit-touch-callout:none] [&_video]:[-webkit-touch-callout:none]"
    data-drop-zone
    :class="[
      fullscreen ? 'fixed inset-0 bg-slideshow-matt flex z-overlay compact:flex-col' : 'absolute inset-0 w-full h-full bg-slideshow-matt flex z-overlay',
      { 'slideshow-chrome-autohide': chromeAutoHides, 'slideshow-chrome-idle': chromeAutoHides && chromeIdle },
    ]"
    @pointerdown.capture="handleChromePointerDown"
    @pointermove.capture="handleChromePointerMove"
    @dragover.prevent
    @drop.prevent
    @keydown.esc="handleKeydown"
  >
    <!-- Draggable region for moving the window (below the floating chrome buttons) -->
    <div
      data-window-drag-region
      class="absolute top-0 left-0 right-0 h-14 z-chrome"
      style="-webkit-app-region: drag"
    />

    <!-- Right sidebar -->
    <component
      :is="slideshowCompact ? Sheet : 'div'"
      v-bind="slideshowCompact ? { show: showSidebar, maxHeight: '88dvh' } : { class: 'contents' }"
      @close="showSidebar = false"
    >
    <SlideshowInfoPanel
      v-if="showSidebar"
      ref="infoPanelRef"
      :content-only="slideshowCompact"
      :show-markers="slideshowCompact"
      :current-item="currentPayloadItem"
      :is-trash-view="isTrashView"
      :is-current-item-trashed="isCurrentItemTrashed"
      :available-markers="availableMarkers"
      :focus-mode="focusMode"
      :marker-update-trigger="markerUpdateTrigger"
      :media-projects="mediaProjects"
      :media-collections="mediaCollections"
      :descendants="descendants"
      :inspired-descendants="inspiredDescendants"
      :faces="faces"
      :chat-info="chatInfo"
      :chat-info-loading="chatInfoLoading"
      :production-editor="!slideshowCompact && production.hasControls.value ? production.editor.value : null"
      @save-production="saveProduction"
      @restore="handleRestoreCurrentItem"
      @permanent-delete="handlePermanentDeleteCurrentItem"
      @download="downloadMedia"
      @filter-by-tag="filterByTag"
      @navigate-to-collection="navigateToCollection"
      @navigate-to-project="navigateToProject"
      @navigate-to-source-media="navigateToSourceMedia"
      @view-in-tool="viewInTool"
      @open-flow="openFlowFromInfo"
      @jump-to-chat="jumpToChat"
      @package-rebuilt="handlePackageRebuilt"
      @toggle-marker="toggleMarker"
      @tags-updated="handleTagsUpdated"
      @compare-with-source="handleCompareWithSource"
      @edit-image="handleEditImage"
      @download-version="downloadVersion"
      @view-lineage="handleViewLineage"
      @show-made-with="showWhatItMade"
      @share-to-cloud="openShareLink"
    />
    </component>



    <!-- Back button (when viewing source image) -->
    <button
      v-if="!slideshowCompact && !focusMode && isViewingSource"
      class="absolute top-1.5 left-4 bg-black/40 backdrop-blur-md border-none text-white text-sm px-3 h-9 rounded-md cursor-pointer z-chrome transition-all hover:bg-black/60 flex items-center gap-2"
      @click="goBackFromSource"
      title="Back to original image"
    >
      <svg class="w-icon-canvas h-icon-canvas" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M10.5 19.5L3 12m0 0l7.5-7.5M3 12h18" />
      </svg>
      Back
    </button>

    <!-- Exit Set button (when browsing inside a set) -->
    <button
      v-if="!slideshowCompact && !focusMode && isViewingSet"
      class="absolute top-1.5 left-4 bg-black/40 backdrop-blur-md border-none text-white text-sm px-3 h-9 rounded-md cursor-pointer z-chrome transition-all hover:bg-black/60 flex items-center gap-2"
      @click="exitSetView"
      title="Exit set and return to main slideshow"
    >
      <svg class="w-icon-canvas h-icon-canvas" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M10.5 19.5L3 12m0 0l7.5-7.5M3 12h18" />
      </svg>
      Exit Set
    </button>

    <!-- Exit Grid Cell button (when viewing expanded cell in a grid) -->
    <!-- Visible even in focus mode so user can navigate back -->
    <button
      v-if="!slideshowCompact && isViewingGrid"
      class="absolute top-1.5 left-4 bg-black/40 backdrop-blur-md border-none text-white text-sm px-3 h-9 rounded-md cursor-pointer z-chrome transition-all hover:bg-black/60 flex items-center gap-2"
      @click="exitGridView"
      title="Return to grid overview (Esc)"
    >
      <svg class="w-icon-canvas h-icon-canvas" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M10.5 19.5L3 12m0 0l7.5-7.5M3 12h18" />
      </svg>
      Back to Grid
    </button>

    <div
      v-if="!slideshowCompact && !focusMode && currentLabel"
      class="app-no-drag absolute top-1.5 z-chrome flex h-9 max-w-[50%] -translate-x-1/2 items-center truncate text-[13px] text-content-secondary"
      :style="{ left: showSidebar ? 'calc(50% - 192px)' : '50%' }"
    ><span class="truncate">{{ currentLabel }}</span></div>

    <!-- Grid view title indicator (centered over image area, accounting for sidebar) -->
    <!-- Visible even in focus mode so user can see position and navigate back -->
    <div
      v-if="isViewingGrid && currentGridView"
      class="app-no-drag absolute top-1.5 compact:top-[calc(var(--safe-top,0px)+68px)] -translate-x-1/2 z-chrome flex flex-col items-center"
      :style="{ left: (showSidebar && !focusMode && !slideshowCompact) ? 'calc(50% - 192px)' : '50%' }"
    >
      <!-- Compact pill indicator with editable title -->
      <div
        ref="gridTitleContainer"
        class="bg-black/40 backdrop-blur-md px-4 h-9 compact:h-12 compact:px-5 rounded-md compact:rounded-full flex items-center justify-center gap-2"
        :class="[
          !currentGridView.title ? 'cursor-text' : (isEditingGridTitle ? 'cursor-text' : 'cursor-pointer')
        ]"
        :style="{
          minWidth: gridTitleContainerWidth ? `${gridTitleContainerWidth}px` : undefined
        }"
        @dblclick.stop="startEditingGridTitle"
      >
        <!-- Editing mode -->
        <input
          v-if="isEditingGridTitle"
          v-model="editingGridTitle"
          @keydown.enter="saveGridTitle"
          @keydown.esc="cancelGridTitleEdit"
          @blur="saveGridTitle"
          @click.stop
          @dblclick.stop
          class="bg-transparent text-white text-sm font-medium outline-none border-none text-center w-full"
          placeholder="Name this grid..."
          ref="gridTitleInput"
        />
        <!-- Display mode with title -->
        <span
          v-else-if="currentGridView.title"
          class="text-white text-sm font-medium max-w-64 truncate"
        >{{ currentGridView.title }}</span>
        <!-- Display mode without title (placeholder) -->
        <span
          v-else
          class="text-white/50 text-sm italic"
          @click.stop="startEditingGridTitle"
        >Name this grid...</span>
      </div>

    </div>

    <!-- Set view title indicator (centered over image area, accounting for sidebar) -->
    <div
      v-if="!focusMode && isViewingSet && currentSetView"
      ref="setTitleContainer"
      class="app-no-drag absolute top-1.5 compact:top-[calc(var(--safe-top,0px)+68px)] -translate-x-1/2 z-chrome bg-black/40 backdrop-blur-md px-4 h-9 compact:h-12 compact:px-5 rounded-md compact:rounded-full flex items-center justify-center"
      :class="[
        !currentSetView.title ? 'cursor-text' : (isEditingSetTitle ? 'cursor-text' : 'cursor-pointer')
      ]"
      :style="{
        left: (showSidebar && !focusMode && !slideshowCompact) ? 'calc(50% - 192px)' : '50%',
        minWidth: setTitleContainerWidth ? `${setTitleContainerWidth}px` : undefined
      }"
      @dblclick.stop="startEditingSetTitle"
    >
      <!-- Editing mode -->
      <input
        v-if="isEditingSetTitle"
        v-model="editingSetTitle"
        @keydown.enter="saveSetTitle"
        @keydown.esc="cancelSetTitleEdit"
        @blur="saveSetTitle"
        @click.stop
        @dblclick.stop
        class="bg-transparent text-white text-sm font-medium outline-none border-none text-center w-full"
        placeholder="Name this set..."
        ref="setTitleInput"
      />
      <!-- Display mode with title -->
      <span
        v-else-if="currentSetView.title"
        class="text-white text-sm font-medium max-w-64 truncate"
      >{{ currentSetView.title }}</span>
      <!-- Display mode without title (placeholder) -->
      <span
        v-else
        class="text-white/50 text-sm italic"
        @click.stop="startEditingSetTitle"
      >Name this set...</span>
    </div>

    <!-- Set overview title indicator (when viewing set overview, before entering) -->
    <div
      v-if="!focusMode && isSet && !isViewingSet"
      ref="setOverviewTitleContainer"
      class="app-no-drag absolute top-1.5 compact:top-[calc(var(--safe-top,0px)+68px)] -translate-x-1/2 z-chrome bg-black/40 backdrop-blur-md px-4 h-9 compact:h-12 compact:px-5 rounded-md compact:rounded-full flex items-center justify-center"
      :class="[
        !setOverviewData?.title ? 'cursor-text' : (isEditingSetOverviewTitle ? 'cursor-text' : 'cursor-pointer')
      ]"
      :style="{
        left: (showSidebar && !focusMode && !slideshowCompact) ? 'calc(50% - 192px)' : '50%',
        minWidth: setOverviewTitleContainerWidth ? `${setOverviewTitleContainerWidth}px` : undefined
      }"
      @dblclick.stop="startEditingSetOverviewTitle"
    >
      <!-- Editing mode -->
      <input
        v-if="isEditingSetOverviewTitle"
        v-model="editingSetOverviewTitle"
        @keydown.enter="saveSetOverviewTitle"
        @keydown.esc="cancelSetOverviewTitleEdit"
        @blur="saveSetOverviewTitle"
        @click.stop
        @dblclick.stop
        class="bg-transparent text-white text-sm font-medium outline-none border-none text-center w-full"
        placeholder="Name this set..."
        ref="setOverviewTitleInput"
      />
      <!-- Display mode with title -->
      <span
        v-else-if="setOverviewData?.title"
        class="text-white text-sm font-medium max-w-64 truncate"
      >{{ setOverviewData.title }}</span>
      <!-- Display mode without title (placeholder) -->
      <span
        v-else
        class="text-white/50 text-sm italic"
        @click.stop="startEditingSetOverviewTitle"
      >Name this set...</span>
    </div>

    <!-- Grid overview title indicator (when viewing grid overview, before entering) -->
    <!-- Compact: starts at the left edge and stops short of Compare. -->
    <div
      v-if="!focusMode && isGrid && !isViewingGrid && !(slideshowCompact && gridMultiSelectMode)"
      ref="gridOverviewTitleContainer"
      class="app-no-drag absolute top-1.5 compact:top-[calc(var(--safe-top,0px)+68px)] -translate-x-1/2 compact:translate-x-0 z-chrome bg-black/40 backdrop-blur-md px-4 h-9 compact:h-12 compact:px-5 rounded-md compact:rounded-full flex items-center justify-center"
      :class="[
        !gridOverviewData?.title ? 'cursor-text' : (isEditingGridOverviewTitle ? 'cursor-text' : 'cursor-pointer')
      ]"
      :style="{
        left: slideshowCompact ? '16px' : (showSidebar && !focusMode) ? 'calc(50% - 192px)' : '50%',
        maxWidth: slideshowCompact ? 'calc(100% - 124px)' : undefined,
        minWidth: gridOverviewTitleContainerWidth ? `${gridOverviewTitleContainerWidth}px` : undefined
      }"
      @dblclick.stop="startEditingGridOverviewTitle"
    >
      <!-- Editing mode -->
      <input
        v-if="isEditingGridOverviewTitle"
        v-model="editingGridOverviewTitle"
        @keydown.enter="saveGridOverviewTitle"
        @keydown.esc="cancelGridOverviewTitleEdit"
        @blur="saveGridOverviewTitle"
        @click.stop
        @dblclick.stop
        class="bg-transparent text-white text-sm font-medium outline-none border-none text-center w-full"
        placeholder="Name this grid..."
        ref="gridOverviewTitleInput"
      />
      <!-- Display mode with title -->
      <span
        v-else-if="gridOverviewData?.title"
        class="text-white text-sm font-medium max-w-64 truncate"
      >{{ gridOverviewData.title }}</span>
      <!-- Display mode without title (placeholder) -->
      <span
        v-else
        class="text-white/50 text-sm italic"
        @click.stop="startEditingGridOverviewTitle"
      >Name this grid...</span>
    </div>

    <!-- Compare button (when viewing grid overview) -->
    <div
      v-if="!focusMode && isGrid && !isViewingGrid"
      class="app-no-drag absolute top-1.5 compact:top-[calc(var(--safe-top,0px)+68px)] h-9 compact:h-12 z-chrome flex items-center"
      :style="{ right: (showSidebar && !focusMode && !slideshowCompact) ? '468px' : slideshowCompact ? '16px' : '84px' }"
    >
      <!-- Initial compare button (not in compare mode) -->
      <button
        v-if="!gridMultiSelectMode"
        class="bg-black/40 backdrop-blur-md border-none text-white text-xs px-3 h-8 rounded-full cursor-pointer transition-all hover:bg-black/60 flex items-center"
        @click="toggleGridMultiSelectMode"
        title="Select 2 cells to compare"
      >
        Compare
      </button>

      <!-- Compare mode controls (grouped pill) -->
      <div
        v-else
        class="bg-black/40 backdrop-blur-md border border-white/10 rounded-full h-9 flex items-center gap-2 pl-4 pr-2"
      >
        <!-- Label and count -->
        <span class="text-white/60 text-xs">
          Comparing
        </span>
        <span class="text-white text-xs font-medium">
          {{ gridSelectedCells.length }}/2
        </span>
        <!-- Compare action button (enabled when 2 selected) -->
        <button
          :disabled="gridSelectedCells.length !== 2"
          :class="[
            'border-none text-xs px-3 h-6 rounded-full transition-all flex items-center',
            gridSelectedCells.length === 2
              ? 'bg-accent text-accent-on cursor-pointer hover:bg-accent/90'
              : 'bg-white/10 text-white/40 cursor-not-allowed'
          ]"
          @click="compareGridCells"
          title="Compare selected cells"
        >
          Compare
        </button>
        <!-- Cancel button -->
        <button
          class="border-none text-white/60 hover:text-white h-6 w-6 rounded-full cursor-pointer transition-all hover:bg-white/10 flex items-center justify-center"
          @click="toggleGridMultiSelectMode"
          title="Cancel"
        >
          <svg class="w-icon-nav h-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 18 18 6M6 6l12 12" />
          </svg>
        </button>
      </div>
    </div>

    <!-- Gallery chrome stays separate from the image's marker actions. -->
    <div v-if="slideshowCompact && !compactImmersive" class="relative z-chrome flex shrink-0 items-center justify-between bg-slideshow-matt pb-2 pt-[calc(var(--safe-top,0px)+8px)]" :style="{ paddingLeft: 'calc(var(--safe-left, 0px) + 12px)', paddingRight: 'calc(var(--safe-right, 0px) + 12px)', WebkitAppRegion: 'no-drag' }">
      <button class="compact-bar-btn" :aria-label="isViewingSource || isViewingSet || isViewingGrid ? 'Back' : 'Close slideshow'" @click="isViewingSource ? goBackFromSource() : isViewingGrid ? exitGridView() : isViewingSet ? exitSetView() : handleCloseClick()">
        <ArrowLeftIcon v-if="isViewingSource || isViewingSet || isViewingGrid" class="h-icon-canvas w-icon-canvas" /><XMarkIcon v-else class="h-icon-canvas w-icon-canvas" />
      </button>
      <div class="pointer-events-none absolute left-1/2 flex max-w-[calc(100%-296px)] -translate-x-1/2 flex-col items-center leading-tight">
        <span v-if="currentLabel" class="max-w-full truncate text-[12.5px] text-content">{{ currentLabel }}</span>
        <span class="whitespace-nowrap font-mono text-xs tabular-nums text-content-tertiary">
          <template v-if="isViewingGrid && currentGridView"><span class="text-content-secondary">{{ gridLinearPosition }}</span> / {{ gridTotalCells }}</template>
          <template v-else><span class="text-content-secondary">{{ effectiveIndex + 1 }}</span> / {{ effectiveTotalCount }}</template>
        </span>
      </div>
      <div class="flex items-center">
        <button @click="toggleSlideshow" :class="['compact-bar-btn', { '!text-live': isPlaying }]" :aria-label="isPlaying ? 'Pause' : 'Play slideshow'">
          <PauseIcon v-if="isPlaying" class="h-icon-canvas w-icon-canvas" /><PlayIcon v-else class="h-icon-canvas w-icon-canvas" />
        </button>
        <button @click="showSidebar = true" class="compact-bar-btn" aria-label="Info"><InformationCircleIcon class="h-icon-canvas w-icon-canvas" /></button>
        <button @click="compactImmersive = true" class="compact-bar-btn" aria-label="Full screen"><ArrowsPointingOutIcon class="h-icon-canvas w-icon-canvas" /></button>
      </div>
    </div>

    <!-- Package header: the deliverable's name and its exports, the same
         header the artifact viewer gives a package in chat. Centered over
         the stage like the grid title, shifted when the sidebar is open. -->
    <div
      v-if="isPackage && !slideshowCompact && !isViewingSource"
      class="absolute top-1.5 -translate-x-1/2 z-chrome flex items-center h-9 pl-4 pr-1 rounded-md bg-black/40 backdrop-blur-md"
      :style="{ left: (showSidebar && !focusMode) ? 'calc(50% - 192px)' : '50%', WebkitAppRegion: 'no-drag' }"
    >
      <span class="text-white text-sm font-medium max-w-72 truncate">{{ packageTitle }}</span>
      <span class="w-px h-5 bg-white/15 mx-3" aria-hidden="true" />
      <button
        type="button"
        class="border-none bg-transparent h-8 px-3 rounded-full flex items-center gap-1.5 text-xs font-medium text-white/85 hover:text-white hover:bg-white/10 transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-default"
        :disabled="downloadingPackage"
        title="Download ZIP"
        @click="downloadPackage('zip')"
      >
        <ArchiveBoxIcon class="w-icon-nav h-icon-nav text-accent" />
        Download ZIP
      </button>
      <button
        type="button"
        class="border-none bg-transparent h-8 px-3 rounded-full flex items-center gap-1.5 text-xs font-medium text-white/85 hover:text-white hover:bg-white/10 transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-default"
        :disabled="downloadingPackage"
        title="Download PDF"
        @click="downloadPackage('pdf')"
      >
        <DocumentArrowDownIcon class="w-icon-nav h-icon-nav text-accent" />
        Download PDF
      </button>
    </div>

    <!-- Close button: sits in the top band, off the art (floats only in focus mode) -->
    <button
      v-if="!slideshowCompact"
      class="absolute top-1.5 flex h-9 w-9 items-center justify-center rounded-md border-none cursor-pointer z-chrome transition-colors"
      :class="focusMode ? 'bg-black/40 text-white backdrop-blur-md hover:bg-black/60' : 'bg-transparent text-content-tertiary hover:bg-overlay-light hover:text-content'"
      :style="{ right: (showSidebar && !focusMode) ? '400px' : '12px', WebkitAppRegion: 'no-drag' }"
      @click="handleCloseClick"
      title="Close slideshow"
      aria-label="Close slideshow"
    ><XMarkIcon class="h-icon-canvas w-icon-canvas" /></button>

    <!-- Caption (bottom) -->

    <!-- Media display -->
    <div
      ref="mediaContainer"
      class="flex-1 flex items-center justify-center relative transition-all duration-300 compact:min-h-0"
      @touchstart.capture="handleTouchStart"
      @touchmove.capture="handleTouchMove"
      @touchend.capture="handleTouchEnd"
      @touchcancel.capture="cancelSlideshowTouch"
      @click.capture="suppressSlideshowSwipeClick"
      @contextmenu="handleStageContextMenu"
      :style="mediaMargins"
    >
      <div v-if="!displayItem" class="text-content">Loading...</div>
      <!-- Placeholder for deleted/trashed items (rare edge case) -->
      <div
        v-else-if="displayItem._placeholder"
        class="flex flex-col items-center justify-center gap-4 text-content-muted"
      >
        <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1" stroke="currentColor" class="w-24 h-24" data-stroke="own">
          <path stroke-linecap="round" stroke-linejoin="round" d="m14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 0 1-2.244 2.077H8.084a2.25 2.25 0 0 1-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 0 0-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 0 1 3.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 0 0-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 0 0-7.5 0" />
        </svg>
        <span class="text-lg">Image no longer available</span>
      </div>

      <!-- Grid viewer (needs its own scrolling, uses absolute positioning to fill container) -->
      <!-- Only show when viewing grid overview (not when viewing an expanded cell) -->
      <GridViewer
        v-else-if="isGrid && !isViewingGrid"
        ref="gridViewerRef"
        :key="`grid-${displayItem?.id}-${refreshKey}`"
        :media-id="mediaIdOf(displayItem)"
        :multi-select-mode="gridMultiSelectMode"
        :toggles-inset="gridTogglesInset"
        @back="close"
        @select-cell="handleGridCellSelect"
        @selection-change="handleGridSelectionChange"
        @loaded="handleGridOverviewLoaded"
        class="absolute inset-0"
        :style="galleryPictureStyle"
      />

      <!-- Wrapper fills container; w-full h-full + object-contain scales to fit -->
      <div
        v-else
        ref="mediaContainerRef"
        class="relative w-full h-full flex items-center justify-center bg-slideshow-matt overflow-hidden"
        :class="pictureGesturesEnabled() ? 'touch-none' : 'touch-pan-y'"
        @wheel="handleWheel"
        @pointerdown="startPan"
        @pointermove="doPan"
        @pointerup="endPan"
        @pointercancel="endPan"
        @click="handleDoubleTap"
      >
        <div v-if="galleryPreview" class="absolute inset-0 pointer-events-none bg-slideshow-matt" :style="galleryPreviewStyle" aria-hidden="true">
          <MediaImage
            :media-id="mediaIdOf(galleryPreview)"
            :file-hash="galleryPreview.file_hash"
            :file-format="galleryPreview.file_format"
            :thumbnail="getMediaType(galleryPreview) === 'video'"
            :thumbnail-size="1024"
            tier="screen"
            :pixel-width="galleryPreview.width"
            :pixel-height="galleryPreview.height"
            :file-size="galleryPreview.file_size"
            thumbnail-mode="fit"
            contain
            background-class="bg-slideshow-matt"
            :has-alpha="galleryPreview.has_alpha"
            loading="eager"
            :queued="false"
            :draggable="false"
            :enable-context-menu="false"
            container-class="w-full h-full"
            img-class="w-full h-full object-contain !transition-none"
          />
        </div>
        <!-- Audio player -->
        <AudioPlayer
          v-if="isAudio"
          :style="galleryPictureStyle"
          :key="`audio-${displayItem?.id}-${refreshKey}`"
          :src="getMediaFileUrl(displayItem.file_hash)"
          :media-id="mediaIdOf(displayItem)"
          :title="displayItem.original_filename"
          :duration="displayItem.duration"
          :autoplay="mobileAutoplayAllowed"
        />

        <!-- Markdown viewer -->
        <MarkdownViewer
          v-else-if="isText"
          :style="galleryPictureStyle"
          :key="`markdown-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
        />

        <!-- Set overview: show all items in a wrap panel (only when not already viewing a set) -->
        <SetOverview
          v-else-if="isSet && !isViewingSet"
          :style="galleryPictureStyle"
          :key="`set-overview-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          @select-item="handleSetItemSelect"
          @loaded="handleSetOverviewLoaded"
          class="absolute inset-0"
        />

        <!-- Layout viewer -->
        <LayoutViewer
          v-else-if="isLayout"
          :style="galleryPictureStyle"
          @document-touchstart="handleTouchStart"
          @document-touchmove="handleTouchMove"
          @document-touchend="handleTouchEnd"
          @document-touchcancel="cancelSlideshowTouch"
          @document-click="suppressSlideshowSwipeClick"
          @document-keydown="handleKeydown"
          @document-contextmenu="handleContextMenu($event, displayItem)"
          :key="`layout-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          class="absolute inset-0"
        />

        <!-- SVG viewer -->
        <SvgViewer
          v-else-if="isVector"
          :style="galleryPictureStyle"
          :key="`svg-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          class="absolute inset-0"
        />

        <!-- Sprite player: full-bleed stage with its own floating transport -->
        <SpritePlayer
          v-else-if="isSprite"
          :style="galleryPictureStyle"
          :key="`sprite-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          overlay
          class="absolute inset-0"
        />

        <!-- Contact sheet: the page itself, read-only here; it is reviewed
             in the chat it belongs to. -->
        <ContactSheetViewer
          v-else-if="isSheet"
          :style="galleryPictureStyle"
          :key="`sheet-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          readonly
          class="absolute inset-0"
        />

        <!-- Element: what's inside, readable. Edits happen in chat. -->
        <ElementViewer
          v-else-if="isElement"
          :style="galleryPictureStyle"
          :key="`element-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          :compact="slideshowCompact"
          @contextmenu="handleContextMenu($event, displayItem)"
          class="absolute inset-0"
        />

        <!-- Package: the cover page, full bleed. Its facts and its rebuild
             live in the media info panel, not in a second sidebar here. -->
        <PackageViewer
          v-else-if="isPackage"
          :style="galleryPictureStyle"
          :key="`package-${displayItem?.id}-${refreshKey}`"
          :media-id="mediaIdOf(displayItem)"
          @escape="handleKeydown"
          @key="handleKeydown"
          @frame-contextmenu="handleContextMenu($event, displayItem)"
          class="absolute inset-0"
        />

        <!-- A video built from clips, with unsaved changes: played live from
             the clips. Its own clicks play and pause it. -->
        <SlideshowProductionPicture
          v-else-if="production.live.value"
          :key="`production-${production.editor.value.key}`"
          :editor="production.editor.value"
          @pointerdown.stop
          @click.stop
          @wheel.stop
          @contextmenu="handleContextMenu($event, displayItem)"
        />

        <!-- Video -->
        <!-- MSE presents repeated A/V fragments on one forward-moving timeline,
             so loop boundaries never trigger a media-element seek. -->
        <video
          v-else-if="isVideo"
          :key="`video-${displayItem?.id}-${refreshKey}`"
          :poster="getThumbnailUrl(displayItem.file_hash, 1024, { mode: 'fit' })"
          :muted="isMuted"
          @contextmenu="handleContextMenu($event, displayItem)"
          :autoplay="mobileAutoplayAllowed"
          playsinline
          :class="[
            'w-full h-full object-contain select-none',
            zoomScale > 1 ? 'cursor-grabbing' : 'cursor-zoom-in'
          ]"
          :style="galleryPictureStyle"
          data-gallery-picture
          ref="videoElement"
          draggable="true"
          data-touch-drag
          @dragstart="handleDragStart"
          @dragend="handleDragEnd"
          @loadedmetadata="handleMediaLoad"
          @ended="handleNativeVideoEnded"
          @error="handleNativeVideoError"
        >
        </video>

        <!-- Image (default) -->
        <div
          v-else
          :class="[
            displayItem.has_alpha === true && mediaLoaded && hasExactDimensions ? 'bg-checker' : 'bg-slideshow-matt',
            zoomScale > 1 ? 'cursor-grabbing' : 'cursor-zoom-in'
          ]"
          :style="[checkerOverlayStyle, galleryPictureStyle]"
          data-gallery-picture
          @contextmenu="handleContextMenu($event, displayItem)"
        >
          <canvas
            v-if="currentEditorFrame"
            ref="liveEditorCanvasElement"
            class="w-full h-full select-none"
            draggable="true"
            data-touch-drag
            @dragstart="handleDragStart"
            @dragend="handleDragEnd"
          />
          <img
            v-else
            :key="`img-${displayItem?.id}-${refreshKey}`"
            :src="recoveredImageUrl(heroImageSrc, imageRecoveryRevision)"
            :alt="displayItem.original_filename"
            fetchpriority="high"
            :class="['w-full h-full select-none', hasExactDimensions ? '' : 'object-contain']"
            draggable="true"
            data-touch-drag
            @dragstart="handleDragStart"
            @dragend="handleDragEnd"
            @load="handleMediaLoad"
            @error="imageLoadFailed = true"
          />
          <!-- Unsaved control changes: a slow render's progress, and the wipe
               against the saved picture. -->
          <ControlRenderBar v-if="heroControls.specs.value.length" :item="displayItem" />
          <ControlCompare v-if="heroControls.specs.value.length" :item="displayItem" :saved-src="controlsSavedSrc" />
        </div>
        <!-- A sharper tier is on its way for the zoom; quiet, no text. -->
        <div
          v-if="heroUpgrading"
          class="pointer-events-none absolute bottom-3 right-3 z-chrome rounded-full bg-black/55 p-1.5 backdrop-blur"
          role="status"
          aria-label="Loading full resolution"
          data-hero-upgrading
        >
          <Spinner size="sm" />
        </div>
      </div>

      <!-- Face overlays -->
      <svg
        v-if="currentItem && faces.length > 0 && visibleFaceOverlays.size > 0"
        class="absolute inset-0 w-full h-full pointer-events-none"
        :viewBox="`0 0 ${currentItem.width || 1} ${currentItem.height || 1}`"
        preserveAspectRatio="xMidYMid meet"
        :style="{
          objectFit: 'contain',
          transform: `translate(${panX}px, ${panY}px) scale(${zoomScale})`,
          transformOrigin: 'center center'
        }"
      >
        <g v-for="face in faces.filter(f => visibleFaceOverlays.has(f.id))" :key="face.id">
          <!-- Bounding box -->
          <rect
            :x="face.bbox.x * (currentItem.width || 1)"
            :y="face.bbox.y * (currentItem.height || 1)"
            :width="face.bbox.width * (currentItem.width || 1)"
            :height="face.bbox.height * (currentItem.height || 1)"
            fill="none"
            stroke="currentColor"
            class="text-green-500"
            :stroke-width="Math.max(2, (currentItem.width || 1) * 0.003)"
            stroke-opacity="0.8"
          />

          <!-- Confidence label -->
          <text
            :x="face.bbox.x * (currentItem.width || 1) + 5"
            :y="face.bbox.y * (currentItem.height || 1) - 5"
            fill="currentColor"
            class="text-green-500"
            :font-size="Math.max(12, (currentItem.width || 1) * 0.02)"
            font-family="monospace"
            font-weight="bold"
          >
            {{ (face.confidence * 100).toFixed(1) }}%
          </text>

          <!-- Landmarks -->
          <g v-if="face.landmarks">
            <circle
              v-for="(point, idx) in parseLandmarks(face.landmarks)"
              :key="idx"
              :cx="point.x * (currentItem.width || 1)"
              :cy="point.y * (currentItem.height || 1)"
              :r="Math.max(4, (currentItem.width || 1) * 0.005)"
              fill="currentColor"
              class="text-red-500"
              fill-opacity="1"
            />
          </g>
        </g>
      </svg>

      <!-- Previous button (left side) -->
      <button
        v-if="!focusMode && !isViewingSource && canGoPrevious && !slideshowCompact"
        @click.stop="userPrevious"
        @contextmenu="handleContextMenu($event, displayItem)"
        :class="[
          'absolute left-0 flex items-center justify-start cursor-pointer z-chrome group bg-transparent border-none',
          (isSet || isGrid) ? 'w-14 h-24 top-1/2 -translate-y-1/2' : 'w-48 top-0 bottom-0'
        ]"
        title="Previous (← or A)"
      >
        <div class="ml-3 w-10 h-10 flex items-center justify-center rounded-md bg-transparent group-hover:bg-black/50 group-hover:backdrop-blur-md transition-all">
          <svg fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-icon-canvas h-icon-canvas text-white/0 group-hover:text-white transition-all">
            <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 19.5L8.25 12l7.5-7.5" />
          </svg>
        </div>
      </button>

      <!-- Next button (right side) -->
      <button
        v-if="!focusMode && !isViewingSource && canGoNext && !slideshowCompact"
        @click.stop="userNext"
        @contextmenu="handleContextMenu($event, displayItem)"
        :class="[
          'absolute right-0 flex items-center justify-end cursor-pointer z-chrome group bg-transparent border-none',
          (isSet || isGrid) ? 'w-14 h-24 top-1/2 -translate-y-1/2' : 'w-48 top-0 bottom-0'
        ]"
        title="Next (→ or D)"
      >
        <div class="mr-3 w-10 h-10 flex items-center justify-center rounded-md bg-transparent group-hover:bg-black/50 group-hover:backdrop-blur-md transition-all">
          <svg fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor" class="w-icon-canvas h-icon-canvas text-white/0 group-hover:text-white transition-all">
            <path stroke-linecap="round" stroke-linejoin="round" d="M8.25 4.5l7.5 7.5-7.5 7.5" />
          </svg>
        </div>
      </button>
    </div>

    <!-- A host key pressed while the full-screen chrome is quiet: a word where
         the bar is, without waking the chrome. -->
    <div class="pointer-events-none absolute inset-0" aria-live="polite">
      <Transition leave-active-class="transition-opacity duration-500" leave-to-class="opacity-0">
        <span
          v-if="hostFlash"
          :key="hostFlash.at"
          class="absolute z-chrome flex -translate-x-1/2 -translate-y-1/2 items-center whitespace-nowrap rounded-full bg-black/55 px-3 py-1.5 text-[13px] font-medium backdrop-blur-md"
          :class="hostFlash.tone || 'text-white'"
          :style="{ left: `${hostFlash.x}px`, top: `${hostFlash.y}px` }"
        >{{ hostFlash.text }}</span>
      </Transition>
    </div>

    <!-- Phones: a print's controls take the strip's and the bar's
         place under the picture, so the picture stays in view while they turn. -->
    <div
      v-if="controlsDeckOpen"
      class="relative order-3 flex w-full shrink-0 flex-col border-t border-edge-subtle bg-surface"
      :style="{ height: 'min(48dvh, 26rem)', paddingBottom: 'var(--safe-bottom, 0px)' }"
      data-testid="slideshow-controls-deck"
    >
      <div class="min-h-0 flex-1 overflow-y-auto p-3 custom-scrollbar">
        <template v-if="production.hasControls.value">
          <div class="flex justify-end"><button type="button" class="-mr-1.5 flex h-8 w-8 items-center justify-center rounded-md text-content-secondary hover:bg-overlay-subtle hover:text-content coarse:h-11 coarse:w-11" aria-label="Close controls" data-testid="slideshow-controls-close" @click="compactControls = false"><ChevronDownIcon class="h-4 w-4" /></button></div>
          <SlideshowProductionControls :key="production.editor.value.key" :editor="production.editor.value" @save="saveProduction" />
        </template>
        <ScalableControls v-else :item="displayItem" :columns="slideshowRoomy ? 2 : 1" pin-save>
          <template #header-end>
            <button type="button" class="-mr-1.5 flex h-8 w-8 items-center justify-center rounded-md text-content-secondary hover:bg-overlay-subtle hover:text-content coarse:h-11 coarse:w-11" aria-label="Close controls" data-testid="slideshow-controls-close" @click="compactControls = false"><ChevronDownIcon class="h-4 w-4" /></button>
          </template>
        </ScalableControls>
      </div>
    </div>

    <!-- Image Strip (shows thumbnails from current dataset, or single source image when viewing source) -->
    <!-- Hidden when viewing an expanded grid cell (the grid cell navigation replaces the strip) -->
    <div
      v-if="visibleImageStrip"
      :class="slideshowCompact ? 'relative order-2 w-full shrink-0' : (fullscreen ? 'fixed' : 'absolute')"
      class="bottom-0 left-0 bg-slideshow-matt z-chrome transition-all duration-300 py-2 px-2 compact:pt-3 compact:pb-0"
      :style="{
        paddingLeft: slideshowCompact ? 'calc(var(--safe-left, 0px) + 8px)' : undefined,
        paddingRight: slideshowCompact ? 'calc(var(--safe-right, 0px) + 8px)' : undefined,
        height: `${STRIP_HEIGHT}px`,
        right: (showSidebar && !focusMode) ? `${SIDEBAR_WIDTH}px` : '0px'
      }"
    >
      <!-- When viewing a source image, show single centered thumbnail -->
      <div v-if="isViewingSource && currentItem" class="h-full flex items-center justify-center">
        <div
          class="flex items-center justify-center relative"
          :title="currentItem.original_filename || 'Source image'"
          :style="{ height: `${STRIP_ROW}px` }"
          @contextmenu="handleContextMenu($event, currentItem)"
        >
          <div v-if="currentItem.file_hash" class="w-[96px] h-[96px] compact:w-[52px] compact:h-[52px] bg-matte rounded-none overflow-visible ring-2 ring-selection ring-offset-2 ring-offset-slideshow-matt">
            <MediaImage
              :media-id="mediaIdOf(currentItem)"
              :file-hash="currentItem.file_hash"
              :file-path="currentItem.file_path"
              :file-format="currentItem.file_format"
              :alt="currentItem.original_filename"
              thumbnail
              :thumbnail-size="256"
              :draggable="false"
              :enable-context-menu="false"
              :has-alpha="currentItem.has_alpha"
              container-class="w-full h-full rounded-media overflow-hidden"
              img-class="w-full h-full object-cover"
            />
          </div>
          <!-- Marker badges -->
          <MarkerBadges
            v-if="currentItem.markers && currentItem.markers.length > 0 && !slideshowCompact"
            :markers="currentItem.markers"
            class="absolute bottom-1 left-1"
          />
        </div>
      </div>
      <!-- Set view mode: show set items in strip -->
      <div
        v-else-if="isViewingSet && currentSetView && !slideshowCompact"
        class="flex items-center gap-2 h-full overflow-x-auto px-2"
      >
        <div
          v-for="(item, index) in currentSetView.items"
          :key="item.id"
          @click="setViewIndex = index"
          class="flex-shrink-0 cursor-pointer transition-all relative"
          :title="item.original_filename || `Item ${index + 1}`"
        >
          <div
            class="w-[96px] h-[96px] compact:w-[52px] compact:h-[52px] bg-matte rounded-none transition-all"
            :class="index === setViewIndex ? 'ring-2 ring-selection ring-offset-2 ring-offset-slideshow-matt' : 'ring-2 ring-transparent opacity-80 hover:opacity-100 hover:ring-selection/60'"
          >
            <MediaImage
              :media-id="mediaIdOf(item)"
              :file-hash="item.file_hash"
              :file-path="item.file_path"
              :file-format="item.file_format"
              :alt="item.original_filename"
              draggable="true"
              @dragstart="handleStripDragStart($event, item)"
              @dragend="handleDragEnd"
              thumbnail
              :thumbnail-size="256"
              :enable-context-menu="false"
              :has-alpha="item.has_alpha"
              container-class="w-full h-full rounded-media overflow-hidden"
              img-class="w-full h-full object-cover"
            />
          </div>
          <!-- Marker badges -->
          <MarkerBadges
            v-if="item.markers && item.markers.length > 0 && !slideshowCompact"
            :markers="item.markers"
            class="absolute bottom-1 left-1"
          />
        </div>
      </div>
      <!-- Normal browsing: show full virtualized thumbnail strip -->
      <HorizontalVirtualScroller
        v-else-if="(localTotalCount > 0 && !isViewingSet) || (slideshowCompact && isViewingSet && currentSetView)"
        ref="stripScrollerRef"
        :key="`${isViewingSet}-${isRandomized}-${props.randomSeed}-${stripRefreshKey}`"
        :total-count="isViewingSet ? currentSetView.items.length : localTotalCount"
        :page-provider="isViewingSet ? compactSetStripPage : stripPageProvider"
        :item-getter="isViewingSet ? compactSetStripItem : stripItemGetter"
        :current-index="isViewingSet ? setViewIndex : currentIndex"
        :item-width="slideshowCompact ? STRIP_TILE.sm : STRIP_ROW"
        :item-height="STRIP_ROW"
        :item-gap="slideshowCompact ? STRIP_GAP.sm : 8"
        :gutter="slideshowCompact ? STRIP_GUTTER : 4"
        :height="slideshowCompact ? STRIP_ROW + 2 : STRIP_ROW + 16"
        :class="slideshowCompact ? '[&_.scroll-container]:![scrollbar-width:none] [&_.scroll-container::-webkit-scrollbar]:!hidden' : undefined"
        :chunk-size="50"
        :buffer-size="10"
        :auto-center="true"
      >
        <template v-slot="{ item, index }">
          <div
            @click="!item._isPlaceholder && (isViewingSet ? setViewIndex = index : goToIndex(index))"
            @contextmenu="!item._isPlaceholder && handleContextMenu($event, item)"
            class="flex items-center justify-center transition-all relative"
            :class="item._isPlaceholder ? 'cursor-default' : 'cursor-pointer'"
            :title="item._isPlaceholder ? 'Loading...' : (item.original_filename || `Image ${index + 1}`)"
            :style="{ height: `${STRIP_ROW}px` }"
          >
            <!-- Placeholder skeleton while loading -->
            <div
              v-if="item._isPlaceholder"
              class="w-[96px] h-[96px] compact:w-[52px] compact:h-[52px] bg-surface-raised rounded-media overflow-hidden animate-pulse"
            />
            <!-- Real thumbnail -->
            <div
              v-else-if="item.file_hash"
              class="w-[96px] h-[96px] bg-matte rounded-none overflow-visible transition-all compact:h-[52px] compact:w-[52px] compact:shrink-0 compact:transition-opacity compact:duration-200 compact:ease-out motion-reduce:transition-none"
              :class="slideshowCompact
                ? (index === (isViewingSet ? setViewIndex : currentIndex) ? 'opacity-100 ring-2 ring-selection ring-offset-2 ring-offset-matte' : 'opacity-80')
                : (index === currentIndex ? 'ring-2 ring-selection ring-offset-2 ring-offset-slideshow-matt' : 'ring-2 ring-transparent opacity-80 hover:opacity-100 hover:ring-selection/60')"
            >
              <MediaImage
                :media-id="mediaIdOf(item)"
                :file-hash="item.file_hash"
                :file-path="item.file_path"
                :file-format="item.file_format"
                :alt="item.original_filename"
                draggable="true"
                @dragstart="handleStripDragStart($event, item)"
                @dragend="handleDragEnd"
                thumbnail
                queued
                :thumbnail-size="256"
                :enable-context-menu="false"
                :has-alpha="item.has_alpha"
                container-class="w-full h-full rounded-media overflow-hidden"
                img-class="w-full h-full object-cover"
              />
            </div>
            <!-- Marker badges -->
            <MarkerBadges
              v-if="item.markers && item.markers.length > 0 && !slideshowCompact"
              :markers="item.markers"
              class="absolute bottom-1 left-1"
            />
          </div>
        </template>
      </HorizontalVirtualScroller>
      <div v-else class="px-4 text-content-tertiary text-sm">
        No images available
      </div>
    </div>

    <!-- Grid Mini-Map (bottom-left corner, shows position within grid) -->
    <div
      v-if="isViewingGrid && miniMapConfig"
      class="absolute bottom-4 left-4 z-chrome flex flex-col items-start gap-1"
    >
      <!-- Column header (above mini-map) -->
      <div
        v-if="currentColHeader"
        class="px-2 py-1 rounded bg-black/40 backdrop-blur-md border border-white/10 text-white text-xs max-w-48 truncate"
        :title="currentColHeader"
      >
        {{ currentColHeader }}
      </div>

      <div class="flex items-end gap-1">
        <!-- Mini-map grid -->
        <div
          class="p-2 rounded-lg bg-black/40 backdrop-blur-md border border-white/10 cursor-pointer"
          @click="handleMiniMapClick"
        >
          <div
            ref="miniMapGrid"
            class="grid"
            :style="{
              gridTemplateColumns: `repeat(${miniMapConfig.cols}, ${miniMapConfig.cellSize}px)`,
              gridTemplateRows: `repeat(${miniMapConfig.rows}, ${miniMapConfig.cellSize}px)`,
              gap: miniMapConfig.cellSize >= 6 ? '1px' : '0px'
            }"
          >
            <template v-for="row in miniMapConfig.rows" :key="'row-' + row">
              <div
                v-for="col in miniMapConfig.cols"
                :key="'cell-' + row + '-' + col"
                :class="[
                  'transition-colors',
                  row - 1 === gridViewRow && col - 1 === gridViewCol
                    ? 'bg-accent'
                    : getGridCellContent(row - 1, col - 1)?.resolved
                      ? 'bg-white/30'
                      : 'bg-white/10'
                ]"
                :style="{
                  width: miniMapConfig.cellSize + 'px',
                  height: miniMapConfig.cellSize + 'px'
                }"
              />
            </template>
          </div>
        </div>

        <!-- Row header (to the right of mini-map) -->
        <div
          v-if="currentRowHeader"
          class="px-2 py-1 rounded bg-black/40 backdrop-blur-md border border-white/10 text-white text-xs max-w-48 truncate"
          :title="currentRowHeader"
        >
          {{ currentRowHeader }}
        </div>
      </div>
    </div>

    <!-- Control Bar. Desktop: a floating pill (default vertical, upper-left;
         user-draggable). Phones: a fixed full-width strip at the bottom edge
         that takes its own space below the picture, not a bubble over it. -->
    <div
      v-if="!(slideshowCompact && compactImmersive) && !controlsDeckOpen"
      ref="controlBar"
      :class="[
        slideshowCompact
          ? 'slideshow-control-bar relative order-4 w-full shrink-0 min-h-16 flex items-center gap-1 bg-slideshow-matt z-chrome select-none'
          : (barDocked
              ? ('slideshow-control-bar absolute grid gap-3 z-chrome select-none ' + (controlBarOrientation === 'vertical' ? 'grid-rows-[1fr_auto_1fr] justify-items-center py-3' : 'grid-cols-[1fr_auto_1fr] items-center px-3') + (focusMode ? ' dock-glass backdrop-blur-xl' : ''))
              : 'slideshow-control-bar absolute bottom-8 left-1/2 -translate-x-1/2 flex items-center gap-3 bg-black/40 backdrop-blur-xl px-4 py-2 rounded-full border border-white/10 z-chrome shadow-[0_4px_20px_rgba(0,0,0,0.3)] transition-all duration-200 select-none'),
        { 'cursor-grabbing !transition-none': isDragging && !slideshowCompact },
        { '!bg-black/60': isHovered && !slideshowCompact && !barDocked },
        { 'cursor-grab': !isDragging && !slideshowCompact },
        { 'flex-col px-2 py-4': controlBarOrientation === 'vertical' && !slideshowCompact && !barDocked }
      ]"
      :style="slideshowCompact ? {
        paddingLeft: 'calc(var(--safe-left, 0px) + 12px)',
        paddingRight: 'calc(var(--safe-right, 0px) + 12px)',
        paddingBottom: 'var(--safe-bottom, 0px)',
        minHeight: 'calc(64px + var(--safe-bottom, 0px))',
      } : [controlBarStyle, barColorVars]"
      @mousedown="!slideshowCompact && startDrag($event)"
      :data-dock="barDocked ? shownDock : 'none'"
      @mouseenter="isHovered = true"
      @mouseleave="isHovered = false"
      :title="slideshowCompact ? undefined : 'Drag to reposition'"
    >
      <!-- Phone: the picture's row. Its markers and the host's item state, then
           the host's actions and More; playback sits in the top row. -->
      <template v-if="slideshowCompact">
        <SlideshowMarkerControls class="flex-none" :markers="currentItem ? availableMarkers : []" :is-active="isMarkerActive" :room="compactMarkerRoom" @toggle="toggleMarker" />
        <span ref="compactStart" class="flex flex-none items-center"><slot v-if="contextShown" name="context" part="start" v-bind="contextProps" /></span>
        <div class="min-w-0 flex-1" />
        <span ref="compactEnd" class="flex flex-none items-center"><slot v-if="contextShown" name="context" part="end" v-bind="contextProps" /></span>
        <button v-if="heroControls.specs.value.length || production.hasControls.value" @click="compactControls = true" class="compact-bar-btn relative" aria-label="Controls" data-testid="slideshow-controls-button"><AdjustmentsHorizontalIcon class="h-icon-canvas w-icon-canvas" /><span v-if="heroControls.dirty.value || production.live.value" class="absolute right-2 top-2 h-1.5 w-1.5 rounded-full bg-accent-hi"></span></button>
        <button @click="compactMoreOpen = true" class="compact-bar-btn" aria-label="More"><EllipsisHorizontalIcon class="h-icon-canvas w-icon-canvas" /></button>
      </template>
      <template v-else>
      <!-- Start group: this item's markers. Docked, the transport sits centered
           between the start and end groups. -->
      <div v-if="barDocked || (currentItem && !isViewingGrid && !isViewingSet)" class="flex items-center gap-0.5"
        :class="controlBarOrientation === 'vertical' ? 'flex-col self-start' : 'justify-self-start'">
        <template v-if="currentItem && !isViewingGrid && !isViewingSet">
          <button
            v-for="marker in availableMarkers"
            :key="marker.id"
            @mousedown.stop
            @click.stop="toggleMarker(marker.id)"
            :class="[
              'bg-transparent border-none cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)]',
              isMarkerActive(marker.id) ? '' : 'text-[color:var(--bar-fg)] hover:text-[color:var(--bar-hover-fg)]'
            ]"
            :style="isMarkerActive(marker.id) ? { color: marker.color } : {}"
            :title="isMarkerActive(marker.id) ? `Remove ${marker.name}` : `Add ${marker.name}`"
          >
            <span class="w-icon-canvas h-icon-canvas flex items-center justify-center icon-container" :class="isMarkerActive(marker.id) ? '' : 'marker-glyph-off'" v-html="sanitizeSvg(marker.icon_svg)" />
          </button>
        </template>
        <slot v-if="contextShown" name="context" part="start" v-bind="contextProps" />
      </div>
      <div v-if="!barDocked && (availableMarkers.length > 0 || $slots.context) && currentItem && !isViewingGrid && !isViewingSet" :class="['bg-white/20 self-center', controlBarOrientation === 'vertical' ? 'w-5 h-px' : 'w-px h-5']"></div>
      <div :class="['flex items-center gap-3', { 'flex-col': controlBarOrientation === 'vertical' }]">
      <!-- Cluster 1 — Playback: shuffle · play/pause · loop · interval · volume -->
      <div :class="['flex gap-2', { 'flex-col': controlBarOrientation === 'vertical' }]">
        <!-- Shuffle button -->
        <button
          @click="toggleRandomize"
          :class="[
            'bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]',
            { '!text-live hover:!text-live/80': isRandomized }
          ]"
          title="Toggle shuffle (r)"
        >
          <ArrowsRightLeftIcon class="w-icon-canvas h-icon-canvas" />
        </button>

        <!-- Play / Pause (explicit) -->
        <button
          @click="toggleSlideshow"
          :class="[
            'bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]',
            { '!text-live hover:!text-live/80': isPlaying }
          ]"
          :title="isPlaying ? 'Pause (space)' : 'Play slideshow (space)'"
        >
          <PauseIcon v-if="isPlaying" class="w-icon-canvas h-icon-canvas" />
          <PlayIcon v-else class="w-icon-canvas h-icon-canvas" />
        </button>

        <!-- Loop -->
        <button
          @click="toggleLoop"
          :class="[
            'text-[16px] text-[color:var(--bar-fg)] cursor-pointer transition-all bg-transparent border-none p-1.5 rounded-md leading-none flex items-center justify-center w-8',
            { '!text-live hover:!text-live/80': loopEnabled },
            'hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]'
          ]"
          title="Toggle loop (l)"
        >
          ↻
        </button>

        <!-- Click speaker to mute/unmute; hover for the volume popup (video only) -->
        <div
          v-if="isVideo"
          class="relative"
          ref="volumeButtonRef"
          @mouseenter="onVolumeHoverEnter"
          @mouseleave="onVolumeHoverLeave"
        >
          <button
            @click="toggleMute"
            :class="[
              'bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all',
              { '!text-live hover:!text-live/80': !isMuted },
              'hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]'
            ]"
            title="Mute/unmute (m) — hover for volume"
          >
            <SpeakerWaveIcon v-if="!isMuted && volume > 0.5" class="w-icon-canvas h-icon-canvas" />
            <SpeakerWaveIcon v-else-if="!isMuted && volume > 0" class="w-icon-canvas h-icon-canvas scale-90" />
            <SpeakerXMarkIcon v-else class="w-icon-canvas h-icon-canvas" />
          </button>
          <!-- Volume popup with mute + slider -->
          <div
            v-if="showVolumeSlider"
            ref="volumeSliderRef"
            :class="[
              'absolute bg-black/70 backdrop-blur-xl rounded-lg border border-white/10 shadow-[0_4px_20px_rgba(0,0,0,0.4)] z-menu',
              controlBarOrientation === 'vertical'
                ? [barDocked && shownDock === 'right' ? 'right-full mr-2' : 'left-full ml-2', 'top-1/2 -translate-y-1/2 px-2 py-2 flex items-center gap-2']
                : volumePopupOpensDown
                  ? 'top-full mt-2 left-1/2 -translate-x-1/2 px-2 py-2 flex flex-col items-center gap-2'
                  : 'bottom-full mb-2 left-1/2 -translate-x-1/2 px-2 py-2 flex flex-col items-center gap-2'
            ]"
            @mousedown.stop
          >
            <template v-if="controlBarOrientation === 'vertical'">
              <button
                @click="toggleMute"
                :class="[
                  'bg-transparent border-none cursor-pointer p-1 flex items-center justify-center rounded-md transition-all',
                  isMuted ? 'text-white/40 hover:text-white' : 'text-live hover:text-live/80'
                ]"
              >
                <SpeakerXMarkIcon v-if="isMuted" class="w-icon-nav h-icon-nav" />
                <SpeakerWaveIcon v-else class="w-icon-nav h-icon-nav" />
              </button>
              <input
                type="range"
                min="0"
                max="1"
                step="0.05"
                :value="volume"
                @input="handleVolumeInput"
                class="volume-slider w-24"
              />
            </template>
            <template v-else>
              <input
                type="range"
                min="0"
                max="1"
                step="0.05"
                :value="volume"
                @input="handleVolumeInput"
                class="volume-slider-vertical h-24"
                orient="vertical"
              />
              <button
                @click="toggleMute"
                :class="[
                  'bg-transparent border-none cursor-pointer p-1 flex items-center justify-center rounded-md transition-all',
                  isMuted ? 'text-white/40 hover:text-white' : 'text-live hover:text-live/80'
                ]"
              >
                <SpeakerXMarkIcon v-if="isMuted" class="w-icon-nav h-icon-nav" />
                <SpeakerWaveIcon v-else class="w-icon-nav h-icon-nav" />
              </button>
            </template>
          </div>
        </div>

        <!-- Scrubber visibility (video only). Persisted, so it needs a visible
             switch — the V shortcut alone left people stuck without one. -->
        <button
          v-if="isVideo"
          @click="toggleVideoTransport"
          :class="[
            'bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all',
            { '!text-live hover:!text-live/80': showVideoTransport },
            'hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]'
          ]"
          :title="showVideoTransport ? 'Hide scrubber (v)' : 'Show scrubber (v)'"
        >
          <FilmIcon class="w-icon-canvas h-icon-canvas" />
        </button>
      </div>

      <!-- Interval — its own section, only while the slideshow is running -->
      <template v-if="isPlaying">
        <div :class="[barDocked ? 'bg-edge cursor-grab' : 'bg-white/20 cursor-grab', controlBarOrientation === 'vertical' ? 'w-5 h-px' : 'w-px h-5']"></div>
        <button
          @click="cycleDuration"
          class="text-sm font-medium text-[color:var(--bar-fg)] flex items-center justify-center cursor-pointer transition-all bg-transparent border-none p-1.5 rounded-md min-w-[42px] hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]"
          title="Slideshow interval — click to change (or w/s)"
        >
          <span class="pointer-events-none">{{ currentDuration }}s</span>
        </button>
      </template>

      <div :class="[barDocked ? 'bg-edge cursor-grab' : 'bg-white/20 cursor-grab', controlBarOrientation === 'vertical' ? 'w-5 h-px' : 'w-px h-5']"></div>

      <!-- Cluster 2 — Position -->
      <div
        class="text-xs font-semibold font-mono tabular-nums cursor-grab" :style="{ color: 'var(--bar-strong)' }"
        :class="controlBarOrientation === 'vertical' ? 'flex flex-col gap-0.5 items-center leading-none' : 'min-w-[80px] text-center'"
        @dblclick="toggleOrientation"
        :title="isViewingGrid ? 'Grid position | Arrow keys to navigate | Double-click to toggle orientation' : 'Position | Arrow keys / a/d to navigate | Double-click to toggle orientation'"
      >
        <!-- Grid view: show linear position in reading order -->
        <template v-if="isViewingGrid && currentGridView">
          <template v-if="controlBarOrientation === 'vertical'">
            <div class="text-sm font-semibold">{{ gridLinearPosition }}</div>
            <div class="text-xs opacity-50 font-medium">{{ gridTotalCells }}</div>
          </template>
          <template v-else>
            {{ gridLinearPosition }} / {{ gridTotalCells }}
          </template>
        </template>
        <!-- Normal mode: show linear position -->
        <template v-else-if="controlBarOrientation === 'vertical'">
          <div class="text-sm font-semibold">{{ effectiveIndex + 1 }}</div>
          <div class="text-xs opacity-50 font-medium">{{ effectiveTotalCount }}</div>
        </template>
        <template v-else>
          {{ effectiveIndex + 1 }} / {{ effectiveTotalCount }}
        </template>
      </div>

      <div :class="[barDocked ? 'bg-edge cursor-grab' : 'bg-white/20 cursor-grab', controlBarOrientation === 'vertical' ? 'w-5 h-px' : 'w-px h-5']"></div>

      <!-- Cluster 3 — This image: focus · lineage · show in Finder · markers -->
      <div :class="['flex gap-2', { 'flex-col': controlBarOrientation === 'vertical' }]">
        <!-- Focus mode button -->
        <button
          @click="toggleFocusMode"
          :class="[
            'bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]',
            { '!text-live hover:!text-live/80': focusMode }
          ]"
          title="Toggle focus mode (f)"
        >
          <ArrowsPointingOutIcon class="w-icon-canvas h-icon-canvas" />
        </button>

        <!-- Lineage button -->
        <button
          @click="handleViewLineage"
          class="bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]"
          title="View lineage (t)"
        >
          <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" class="w-icon-canvas h-icon-canvas">
            <circle cx="6" cy="4.5" r="1.75" stroke-width="1.5" />
            <circle cx="14" cy="4.5" r="1.75" stroke-width="1.5" />
            <circle cx="10" cy="15.5" r="1.75" stroke-width="1.5" />
            <path d="M6 6.25V8.5C6 10 7.5 11 10 11M14 6.25V8.5C14 10 12.5 11 10 11M10 11V13.75" stroke-width="1.5" stroke-linecap="round" />
          </svg>
        </button>

        <!-- File icon: click (or Shift+S) reveals the file in Finder.
             Dragging it out to export the file is an undocumented easter egg.
             @mousedown.stop keeps this from starting a control-bar reposition. -->
        <button
          v-if="isDesktop && currentItem"
          draggable="true"
          @mousedown.stop
          @click="revealInFinder"
          @dragstart="handleExportDragStart"
          @dragend="handleDragEnd"
          class="bg-transparent border-none text-[color:var(--bar-fg)] cursor-pointer p-1.5 flex items-center justify-center rounded-md transition-all hover:bg-[color:var(--bar-hover-bg)] hover:text-[color:var(--bar-hover-fg)]"
          title="Show in file manager (⇧S); drag to copy file"
        >
          <DocumentIcon class="w-icon-canvas h-icon-canvas pointer-events-none" />
        </button>

      </div>
      </div>
      <!-- End group: the host's actions for this item. Floating, they follow
           the transport after a divider. -->
      <div v-if="barDocked || ($slots.context && contextShown)" class="flex items-center gap-0.5"
        :class="controlBarOrientation === 'vertical' ? 'flex-col self-end' : 'justify-self-end'">
        <template v-if="$slots.context && contextShown">
          <div v-if="!barDocked" :class="['bg-white/20 self-center', controlBarOrientation === 'vertical' ? 'w-5 h-px my-1' : 'w-px h-5 mx-1.5']"></div>
          <slot name="context" part="end" v-bind="contextProps" />
        </template>
      </div>
      </template>
    </div>

    <!-- Compact: the rest of the bar as a sheet -->
    <Sheet v-if="slideshowCompact" :show="compactMoreOpen" @close="compactMoreOpen = false">
      <div class="pb-2">
        <button v-if="isVideo && canEditVideos && !isTrashView" type="button" class="sheet-row" @click="handleEditImage()"><PencilIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Edit</span></button>
        <button v-if="currentPayloadId" type="button" class="sheet-row" @click="compactMoreOpen = false; openShareLink()"><LinkIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Share link…</span></button>
        <button v-if="nativeShareSupported && currentPayloadId && !isSprite && !isPackage && !isSet && !isGrid && !isLayout" type="button" class="sheet-row" @click="nativeShareMediaId = currentPayloadId; compactMoreOpen = false"><ArrowUpTrayIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Share file…</span></button>
        <button type="button" class="sheet-row" @click="toggleRandomize"><ArrowsRightLeftIcon class="sheet-row-icon" /><span class="flex-1">Shuffle</span><span class="sheet-row-detail" :class="isRandomized ? '!text-live' : ''">{{ isRandomized ? 'on' : 'off' }}</span></button>
        <button type="button" class="sheet-row" @click="toggleLoop"><span class="sheet-row-icon flex items-center justify-center text-[16px] leading-none">↻</span><span class="flex-1">Loop</span><span class="sheet-row-detail" :class="loopEnabled ? '!text-live' : ''">{{ loopEnabled ? 'on' : 'off' }}</span></button>
        <button type="button" class="sheet-row" @click="cycleDuration"><span class="sheet-row-icon flex items-center justify-center text-[11px] font-semibold">{{ currentDuration }}s</span><span class="flex-1">Slideshow interval</span><span class="sheet-row-detail">tap to change</span></button>
        <button v-if="isVideo" type="button" class="sheet-row" @click="toggleMute"><SpeakerXMarkIcon v-if="isMuted" class="sheet-row-icon" /><SpeakerWaveIcon v-else class="sheet-row-icon" /><span class="flex-1">Sound</span><span class="sheet-row-detail" :class="isMuted ? '' : '!text-live'">{{ isMuted ? 'muted' : 'on' }}</span></button>
        <button v-if="isVideo" type="button" class="sheet-row" @click="toggleVideoTransport"><FilmIcon class="sheet-row-icon" /><span class="flex-1">Scrubber</span><span class="sheet-row-detail" :class="showVideoTransport ? '!text-live' : ''">{{ showVideoTransport ? 'shown' : 'hidden' }}</span></button>
        <button type="button" class="sheet-row" @click="toggleImageStrip(); compactMoreOpen = false"><Squares2X2Icon class="sheet-row-icon" /><span class="flex-1">Filmstrip</span><span class="sheet-row-detail" :class="stripWanted ? '!text-live' : ''">{{ stripWanted ? 'shown' : 'hidden' }}</span></button>
        <button v-if="!isElement" type="button" class="sheet-row" @click="compactMoreOpen = false; handleViewLineage()"><ShareIcon class="sheet-row-icon rotate-90" /><span class="flex-1">View lineage</span></button>
        <button v-if="isElement" type="button" class="sheet-row" @click="compactMoreOpen = false; elementActions.refineInChat(currentPayloadId)"><ChatBubbleLeftEllipsisIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Refine in chat</span></button>
        <button v-if="isElement" type="button" class="sheet-row" @click="compactMoreOpen = false; elementActions.rename(currentPayloadId)"><PencilIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Rename</span></button>
        <button v-if="isElement" type="button" class="sheet-row" @click="compactMoreOpen = false; elementActions.setCover(currentPayloadId)"><PhotoIcon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Set cover</span></button>
        <button v-if="isElement" type="button" class="sheet-row" @click="compactMoreOpen = false; showWhatItMade()"><Squares2X2Icon class="sheet-row-icon" :stroke-width="1.75" /><span class="flex-1">Show what it made</span></button>
        <button v-if="isPackage" type="button" class="sheet-row" :disabled="downloadingPackage" @click="compactMoreOpen = false; downloadPackage('zip')"><ArchiveBoxIcon class="sheet-row-icon" /><span class="flex-1">Download ZIP</span></button>
        <button v-if="isPackage" type="button" class="sheet-row" :disabled="downloadingPackage" @click="compactMoreOpen = false; downloadPackage('pdf')"><DocumentArrowDownIcon class="sheet-row-icon" /><span class="flex-1">Download PDF</span></button>
      </div>
    </Sheet>

    <!-- Video transport (bottom center, above the control bar's default spot).
         Toggle with V. -->
    <VideoTransportBar
      v-if="isVideo && showVideoTransport && !(slideshowCompact && compactImmersive)"
      :key="production.live.value ? 'live' : 'saved'"
      :transport="shownTransport"
      :on-surface="slideshowCompact"
      :class="slideshowCompact
        ? 'relative order-1 w-full shrink-0 bg-slideshow-matt px-2 py-1'
        : 'absolute bg-black/40 backdrop-blur-xl border border-white/10 rounded-lg px-3 py-1.5 shadow-[0_4px_20px_rgba(0,0,0,0.3)] w-[620px]'"
      class="z-chrome"
      :style="slideshowCompact ? {
        paddingLeft: 'calc(var(--safe-left, 0px) + 8px)',
        paddingRight: 'calc(var(--safe-right, 0px) + 8px)',
      } : transportBarStyle"
    />

    <!-- Project Picker Modal -->
    <Modal
      :show="showProjectPicker"
      size="custom"
      custom-class="max-h-[80vh] w-full max-w-[400px] flex flex-col"
      @close="closeProjectPicker"
    >
      <template #header>
        <div class="flex items-center justify-between">
          <h2 class="text-lg font-semibold text-content">Projects</h2>
          <button
            class="rounded p-1 text-content-tertiary transition-colors hover:bg-overlay-light hover:text-content"
            @click="closeProjectPicker"
          >
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="h-icon-canvas w-icon-canvas">
              <path d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </template>
      <div class="flex flex-col max-h-[420px]">
              <!-- Search -->
              <div class="px-4 py-3 border-b border-edge-subtle flex-shrink-0">
                <input
                  ref="projectPickerSearch"
                  v-model="projectPickerQuery"
                  type="text"
                  placeholder="Search projects..."
                  class="w-full bg-overlay-subtle border border-edge-subtle rounded px-3 py-1.5 text-xs text-content placeholder:text-content-muted focus:outline-none focus:border-edge"
                />
              </div>
              <div class="overflow-y-auto flex-1 py-1">
                <div v-if="projectPickerLoading" class="px-4 py-3 text-xs text-content-tertiary">Loading...</div>
                <div v-else-if="filteredPickerProjects.length === 0" class="px-4 py-3 text-xs text-content-tertiary">No projects</div>
                <label
                  v-for="project in filteredPickerProjects"
                  :key="project.id"
                  class="flex items-center gap-3 px-4 py-2 hover:bg-overlay-light cursor-pointer transition-colors"
                  :class="{ 'opacity-50 pointer-events-none': projectPickerBusy.has(project.id) }"
                >
                  <input
                    type="checkbox"
                    :checked="projectPickerMembership.has(project.id)"
                    @change="toggleProjectMembership(project.id, $event.target.checked)"
                    class="accent-blue-500 w-3.5 h-3.5"
                  />
                  <span class="text-xs text-content" :class="project.name ? '' : 'italic text-content-muted'">{{ project.name || 'Untitled' }}</span>
                </label>
              </div>
      </div>
    </Modal>

    <!-- Collection Picker Modal -->
    <CollectionPicker
      :visible="showCollectionPicker"
      :media-ids="currentPayloadId ? [currentPayloadId] : []"
      :asset-ids="currentAssetId ? [currentAssetId] : []"
      @close="showCollectionPicker = false"
      @saved="handleCollectionAdded"
    />

    <!-- Export Modal -->
    <ExportModal
      :show="showExportModal"
      :media-ids="exportTargetIds"
      :media-items="exportTargetItems"
      @close="closeExportModal"
    />

    <NativeShareDialog v-if="nativeShareMediaId" :media-id="nativeShareMediaId" @close="nativeShareMediaId = null" />

    <!-- Context Menu (teleports to body) -->
    <MediaContextMenu />
  </div>
</template>

<script setup>
import { reconcileSlideshowCollection } from '../utils/slideshowCollection'
import { useResultTrashTarget, VERSION_SPLIT_EVENT } from '../composables/useSaveAsVersion'
import { ref, computed, onMounted, onUnmounted, onActivated, onDeactivated, watch, nextTick, unref } from 'vue'
import { createSlideshowSwipe } from '../utils/slideshowSwipe'
import { isDrawerEdgeTouch } from '../utils/drawerGesture'
import { STRIP_TILE, STRIP_GAP, STRIP_GUTTER } from '../utils/filmstrip'
import { dockZoneFor, initialDockEdge } from '../utils/slideshowDock'
import { isHostKey } from '../utils/slideshowHostKeys'
import { useSlideshowPresence } from '../composables/useTabNavigation'

import { createSlideshowDwell } from '../utils/slideshowDwell'
import { subscribeImageRecovery, recoveredImageUrl } from '../utils/imageRecovery'
import { mobileForeground, mobileAdvanceReady, mobileAutoplayAllowed, allowMobilePlayback } from '../composables/useMobilePlaybackLifecycle'
import { createMobileKeepAwakeLease, isMobileShell } from '../desktop/mobileBridge'
import { createScreenWakeLock } from '../utils/screenWakeLock'
import { useViewport } from '../composables/useViewport'
import { useBackOverride } from '../composables/useBackOverride'
import { useLightDismiss } from '../composables/useLightDismiss'
import { consumeEscape, isTopmostEscapeLayer } from '../utils/escapeLayers'
import { useRouter } from 'vue-router'
import { useMediaApi } from '../composables/useMediaApi'
import { controlsPreviewUrl, onControlsSaved, useScalableControls } from '../composables/useScalableControls'
import ControlCompare from './scalable/ControlCompare.vue'
import ControlRenderBar from './scalable/ControlRenderBar.vue'
import ScalableControls from './scalable/ScalableControls.vue'
import { useSlideshowProduction } from '../production/useSlideshowProduction'
import SlideshowProductionPicture from '../production/SlideshowProductionPicture.vue'
import { canEditVideos, openVideoEditor, useVideoEditHost } from '../production/openVideoEditor'
import SlideshowProductionControls from '../production/SlideshowProductionControls.vue'
import { useAssetApi } from '../composables/useAssetApi'
import { useAssetTrash } from '../composables/useAssetTrash'
import { isPermanentDeleteEvent } from '../composables/usePermanentDeleteModifier'
import { useTelemetry } from '../composables/useTelemetry'
import { addToast } from '../composables/useToasts'
import { useProvidersApi } from '../composables/useProvidersApi'
import { useMediaContextMenu } from '../composables/useMediaContextMenu'
import { useWebSocket } from '../composables/useWebSocket'
import { useDesktopDrag } from '../composables/useDesktopDrag'
import { createDragPreview, preloadDragPreview, handleDragEnd } from '../composables/useDragPreview'
import { useGlobalKeyboardShortcuts } from '../composables/useGlobalKeyboardShortcuts'
import { useBrowseFilters } from '../composables/useBrowseFilters'
import { useMediaPlayback, useManagedMediaElement } from '../composables/useMediaPlayback'
import { usePrint } from '../composables/usePrint'
import { beginHeroLoad } from '../composables/useThumbnailQueue'
import axios from 'axios'
import {
  SpeakerWaveIcon,
  SpeakerXMarkIcon,
  ArrowsRightLeftIcon,
  ArrowsPointingOutIcon,
  DocumentIcon,
  PlayIcon,
  PauseIcon
} from '@heroicons/vue/24/solid'
import CollectionPicker from './CollectionPicker.vue'
import Modal from './ui/Modal.vue'
import ExportModal from './ExportModal.vue'
import NativeShareDialog from './NativeShareDialog.vue'
import { desktop } from '../desktop'
import { supportsNativeShare } from '../utils/nativeShare'
import { ArrowUpTrayIcon, FilmIcon, LinkIcon, ChatBubbleLeftEllipsisIcon, PencilIcon, PhotoIcon } from '@heroicons/vue/24/outline'
import { elementActions, elementAssetIdOf, showMadeWith } from './elements/useElements'
import { useShareDialog } from '../composables/useShareDialog'
import HorizontalVirtualScroller from './HorizontalVirtualScroller.vue'
import SlideshowMarkerControls from './SlideshowMarkerControls.vue'
import MarkerBadges from './MarkerBadges.vue'
import SlideshowInfoPanel from './SlideshowInfoPanel.vue'
import Sheet from './ui/Sheet.vue'
import { AdjustmentsHorizontalIcon, ChevronDownIcon, XMarkIcon, ArrowLeftIcon, InformationCircleIcon, EllipsisHorizontalIcon, Squares2X2Icon, ShareIcon, ArchiveBoxIcon, DocumentArrowDownIcon } from '@heroicons/vue/24/outline'
import { sanitizeSvg } from '../utils/sanitizeHtml'
import { MediaContextMenu, MediaImage } from './media'
import Spinner from './ui/Spinner.vue'
import { useProgressiveImage, isRemoteBackend } from '../composables/useImageDelivery'
import { neededDevicePx, pickImageTier, tierServesOriginal } from '../utils/imageTiers'
import { formatRemainingTime, getRemainingTimeColor } from '../utils/timeFormat'
import { getMediaType, isVideo as isVideoType, isAudio as isAudioType, isStructured as isStructuredType, isLayout as isLayoutType, isVector as isVectorType, isSprite as isSpriteType, isPackage as isPackageType } from '../utils/mediaTypes'
import { gridLayout } from '../utils/gridToggles'
import { AudioPlayer, MarkdownViewer, GridViewer, SetOverview, LayoutViewer, SvgViewer, SpritePlayer, PackageViewer } from './viewers'
import ContactSheetViewer from './sheets/ContactSheetViewer.vue'
import ElementViewer from './elements/ElementViewer.vue'
import { isElement as isElementType } from '../utils/mediaTypes'
import { makeProfileKey, makeToolDbKey } from '../utils/storageKeys'
import { MseLoopPlayback } from '../utils/mseLoopPlayback'
import { playbackPartUrl, startupRendition } from '../utils/segmentedLoopPlayback'
import { useVideoTransport } from '../composables/useVideoTransport'
import VideoTransportBar from './media/VideoTransportBar.vue'
import { useWorkingContext } from '../composables/useWorkingContext'
import { useOwnerProject } from '../composables/useProjectScope'
import { useWorkspaceTabs, toolInstanceScopedId, toolInstanceRoute } from '../composables/useWorkspaceTabs'
import { openImageEditor } from '../imageEditor/stack/openImageEditor'
import { editorLiveFrame } from '../imageEditor/liveEditorPreview'
import { dirtyEditorAssets } from '../imageEditor/stack/editorDirtyState'
import { getCurrentProfileId } from '../composables/useProfile'
import { getApiBase } from '../apiConfig'
import { useDesktopDownload } from '../composables/useDesktopDownload'
import { assetIdOf, mediaIdOf, hasAssetIdentity } from '../utils/assetIdentity'
import {
  assetHeadSignature,
  normalizeAssetHead,
  replaceAssetHeadInCache,
} from '../utils/assetHeadProjection'
import {
  diffInsertedLiveIds,
  orderLiveAdvanceCandidates,
  orderLiveAdvanceKeys,
  shouldQueueLiveArrival
} from '../utils/slideshowLiveQueue'
import { nearbyPreloadIndices, shouldPreloadVideoBytes } from '../utils/slideshowPreload'
import { preloadAndDecodeImage, isDecodedImageReady, decodedImageUrls, evictDecodedImage } from '../utils/decodedImageCache'
import { evictSlideshowCaches } from '../utils/slideshowEviction'
import { announceProjectAssetsChanged } from '../utils/projectScope'

useSlideshowPresence()

const router = useRouter()
const { setTagFilter, setSimilarFilter } = useBrowseFilters()

const props = defineProps({
  totalCount: {
    type: Number,
    default: 0
  },
  startIndex: {
    type: Number,
    default: 0
  },
  /**
   * Shared media list (preferred). When provided, uses the shared cache
   * for items, ensuring grid and slideshow always see the same order.
   */
  mediaList: {
    type: Object,
    default: null
  },
  /**
   * Page provider function (fallback). Used when mediaList is not provided.
   */
  pageProvider: Function,
  /**
   * Live provider-order item ids for pageProvider-backed streams
   * (generate-forever). Arrival pinning diffs successive values of this list,
   * so pins are 1:1 with items actually entering the provider order — the
   * completion WS event fires before the jobs manager exposes the job (it
   * prefetches media first), so an event-time index lookup would miss.
   */
  liveItemIds: {
    type: Array,
    default: null
  },
  itemLabels: {
    type: Object,
    default: () => ({})
  },
  // The host's keys, for what it adds to the bar through the `context` slot.
  // Called with each key before the slideshow's own and
  // { item, index, next, goTo }; returns null to pass the key on, or what it
  // did: true, or a word ('Kept', { text: '4★', tone }) to confirm it while
  // the full-screen chrome is quiet.
  contextKey: {
    type: Function,
    default: null
  },
  randomSeed: Number,
  randomized: Boolean,
  autoAdvanceOnNew: Boolean,
  inline: {
    type: Boolean,
    default: false
  },
  isTrashView: {
    type: Boolean,
    default: false
  },
  // The slides are parts of a built document of this container type (a contact
  // sheet's media). Delete never reaches them: the document decides its parts.
  containerType: {
    type: String,
    default: null
  },
  // For nested slideshow (viewing source images)
  items: {
    type: Array,
    default: null
  },
  index: {
    type: Number,
    default: 0
  },
  showThumbnailStrip: {
    type: Boolean,
    default: true
  }
})

// Where a picture kept from here is filed: the chat's own project when a chat opened it.
const ownerProjectId = useOwnerProject()

const emit = defineEmits(['close', 'findSimilar', 'update:index', 'update:currentMediaId', 'update:randomized', 'update:randomSeed', 'navigate-to-media', 'compare-with-source'])

const { getThumbnailUrl, getMediaFileUrl, getImageTierUrl, getMseLoopUrls, getMediaItem, fetchMedia, deleteMedia, findMediaIndex, restoreFromTrash, permanentlyDeleteMedia, getMediaFaces, getProjects, addMediaToProject, removeMediaFromProject } = useMediaApi()
const {
  restore: restoreAsset,
  permanentlyDelete: permanentlyDeleteAsset,
  addMarker: addMarkerToAsset,
  removeMarker: removeMarkerFromAsset,
  addToProject: addAssetsToProject,
  removeFromProject: removeAssetFromProject,
  removeFromCollectionSection: removeAssetFromCollectionSection,
  getProjects: getAssetProjects,
  getCollections: getAssetCollections,
  getAssetBrowserItem,
  removeContainerMember,
  revertContainerMembers,
} = useAssetApi()
const { on: onWebSocketEvent } = useWebSocket()
const { cachedTools, fetchProvidersAndTools, getProviderTool } = useProvidersApi()
const { isDesktop, handleDragStart: desktopDragStart, prewarmDragSnapshot, revealMediaFile, openMediaFile } = useDesktopDrag()

// Tooltip nudge for the (otherwise invisible) ⌥ drag-out modifier. Plain drag
// is an in-app transfer everywhere; the file-export modifier only applies in
// the native (Tauri) app.
const contextMenu = useMediaContextMenu()
const videoEditHost = useVideoEditHost()
const { printAssetDetail } = usePrint()

// Track IDs of items we're deleting to avoid double-handling via WebSocket
const deletingItemIds = ref(new Set())

// IDs whose trash request is still in flight: a second Delete on the same
// slide must not send (and count) the removal twice.
const trashInFlightIds = new Set()

// Track IDs of items removed locally (before server refresh) - strip will skip these
const localRemovedIds = ref(new Set())

// Face detection data
const faces = ref([])
const mediaContainer = ref(null)

// Info panel ref (for accessing face overlay visibility)
const infoPanelRef = ref(null)

// Computed: visible face overlays from the info panel
const visibleFaceOverlays = computed(() => {
  return infoPanelRef.value?.visibleFaceOverlays || new Set()
})

// Cache for metadata to avoid re-fetching when navigating back/forth
// Asset + payload keyed: Asset identity stays stable across revisions, while
// faces, lineage and generation metadata belong to the exact payload.
const metadataCache = ref(new Map()) // "assetId:mediaId" -> metadata

function metadataCacheKey(item) {
  const identity = itemIdentity(item)
  const mediaId = itemPayloadId(item)
  return identity && mediaId ? `${identity}:${mediaId}` : null
}

function invalidateMetadataCache(identity) {
  if (!identity) return
  const prefix = `${identity}:`
  for (const key of metadataCache.value.keys()) {
    if (String(key).startsWith(prefix)) metadataCache.value.delete(key)
  }
}

// Flag to prevent watchers from firing during atomic transitions (infinity mode)
const isAtomicTransition = ref(false)

// --- Auto-advance engine (generate-forever) ---------------------------------
// In follow mode, NEW arrivals never swap the on-screen item. Arrivals shift the
// cache/currentIndex only to keep the displayed item's provider position honest,
// then enqueue stable live item keys. A dwell-gated stepper drains that queue one
// visible item at a time, so index churn cannot itself become an advance source.
//
// Minimum on-screen time before an auto-advance step (issue: don't blow past
// images during fast bursts). Videos additionally wait for a natural end.
const FOLLOW_MIN_DWELL_MS = 1500
// performance.now() timestamp when the currently-displayed item was shown. Drives
// the dwell floor for both follow-catch-up and the manual Play timer.
const slideshowDwell = createSlideshowDwell()
const updateNativeKeepAwake = createMobileKeepAwakeLease()
// Desktop and browsers: no screensaver while the slideshow is open and visible.
// Phone shells keep their own play-only lease above.
const setScreenWakeLock = createScreenWakeLock()
// Pending dwell/floor timer (setTimeout handle) and serialization guard for the
// async preload+swap step. There is only ever one of each in flight.
let dwellTimer = null
let stepInFlight = false
let liveAdvanceEpoch = 0
// When true, the next logical MSE loop boundary performs the queued advance.
// False keeps the continuous A/V timeline looping in place.
const videoAdvanceArmed = ref(false)
const liveAdvanceQueue = ref([])

// WebSocket unsubscribe functions (cleaned up in onUnmounted)
const wsUnsubscribers = []

// Slideshow settings helpers (profile-scoped)
function getSettingsKey() {
  return makeProfileKey('slideshow', 'settings')
}

function loadSettings() {
  try {
    const saved = localStorage.getItem(getSettingsKey())
    return saved ? JSON.parse(saved) : {}
  } catch (e) {
    console.error('Failed to load slideshow settings:', e)
    return {}
  }
}

function saveSettings(settings) {
  try {
    localStorage.setItem(getSettingsKey(), JSON.stringify(settings))
  } catch (e) {
    console.error('Failed to save slideshow settings:', e)
  }
}

// Load saved settings
const savedSettings = loadSettings()

// State
const currentIndex = ref(props.items ? props.index : props.startIndex)
const currentMediaId = ref(null) // Track by ID to survive list mutations (prepend/remove)
const isUserNavigating = ref(false) // Flag to distinguish user navigation from index drift
// True when the user is "riding the live stream" and should auto-advance through
// new arrivals. May be true while currentIndex > 0 (the stepper is catching up to
// the newest). The single source of truth for the auto-advance decision.
// INVARIANT: only an explicit user navigation landing on index 0 may set this
// true (synchronously, in the nav functions, so it can never go stale while a
// page loads or during an in-flight step). The baseCurrentItem backstop may only
// clear it. Browse mode (false) = no auto-advance; arrivals only pin.
const followStream = ref((props.items ? props.index : props.startIndex) === 0)
const localTotalCount = ref(props.items ? props.items.length : props.totalCount)
const refreshKey = ref(0) // Used to force image reload without index change
const isPlaying = ref(false)
const loopEnabled = ref(savedSettings.loopEnabled ?? false)
const showInfo = ref(false)

// Global video-channel mute/volume, shared with every video surface and
// persisted by the composable (so muting sticks across close/reopen).
const { videoMuted: isMuted, videoVolume: volume, toggleVideoMute } = useMediaPlayback()
const showVolumeSlider = ref(false)
const volumeSliderRef = ref(null)
const volumeButtonRef = ref(null)
const { removeAssets } = useAssetTrash()
const trashAsset = (assetId, permanent = false) => removeAssets([assetId], permanent)
const resultTrashTarget = useResultTrashTarget()

// A version became an item of its own: entries showing its Media now belong
// to the new item, so that item's trash or update events find them.
function handleVersionSplit(event) {
  const mediaId = Number(event?.detail?.mediaId)
  const assetId = Number(event?.detail?.assetId)
  if (!mediaId || !assetId) return
  let next = null
  for (const [index, item] of itemsCache.value.entries()) {
    if (itemPayloadId(item) !== mediaId || assetIdOf(item) === assetId) continue
    next ??= new Map(itemsCache.value)
    next.set(index, { ...item, asset_id: assetId })
  }
  if (next) itemsCache.value = next
  if (displayItem.value && itemPayloadId(displayItem.value) === mediaId) {
    displayItem.value = { ...displayItem.value, asset_id: assetId }
  }
}
window.addEventListener(VERSION_SPLIT_EVENT, handleVersionSplit)
const { isCompact: slideshowCompact, isRoomy: slideshowRoomy, allowsAutofocus } = useViewport()
// Phones always take the whole screen: inline embedding (chat, tool, flow) is a desktop layout.
const fullscreen = computed(() => !props.inline || slideshowCompact.value)
const compactMoreOpen = ref(false)
// Phones: full screen = only the picture. Entered from the strip's button or
// a tap on the picture; a tap brings the chrome back.
const compactImmersive = ref(false)
// Phones start in the image; the info panel is a swipe-up/tap-away overlay.
const showSidebar = ref(!slideshowCompact.value)

const galleryOffset = ref(0)
const gallerySettling = ref(false)
const galleryHandoff = ref(false)
const galleryPreview = ref(null)
const galleryDirection = ref(1)
let galleryTimer = null
let galleryResetTimer = null
const galleryTransition = computed(() => gallerySettling.value ? 'transform 200ms ease-out' : 'none')
const galleryPictureStyle = computed(() => ({
  transform: `translate(${panX.value + galleryOffset.value}px, ${panY.value}px) scale(${zoomScale.value})`,
  transition: galleryHandoff.value ? 'none' : galleryTransition.value,
  opacity: galleryHandoff.value && galleryPreview.value ? 0 : 1,
}))
const galleryPreviewStyle = computed(() => ({
  transform: galleryHandoff.value ? 'translateX(0)' : `translateX(${galleryOffset.value + galleryDirection.value * (mediaContainerRef.value?.clientWidth || 0)}px)`,
  transition: galleryHandoff.value ? 'none' : galleryTransition.value,
}))
function resetGalleryDrag() {
  clearTimeout(galleryTimer)
  clearTimeout(galleryResetTimer)
  galleryOffset.value = 0
  gallerySettling.value = false
  galleryHandoff.value = false
  galleryPreview.value = null
}
function dragGallery(dx) {
  if (gallerySettling.value || !slideshowCompact.value) return
  const direction = dx < 0 ? 1 : -1
  galleryDirection.value = direction
  const index = isViewingSet.value ? setViewIndex.value + direction : displayAnchorIndex() + direction
  const candidate = isViewingSet.value ? currentSetView.value?.items[index] : itemAtDisplayIndex(index)
  galleryPreview.value = isGalleryMedia(candidate) ? candidate : null
  const available = direction === 1 ? canGoNext.value : canGoPrevious.value
  galleryOffset.value = available ? dx : dx * 0.25
}
function isGalleryMedia(item) {
  return item && ['image', 'video'].includes(getMediaType(item))
}
function releaseGallery(direction) {
  if (direction || gallerySettling.value || !galleryOffset.value) return
  gallerySettling.value = true
  galleryOffset.value = 0
  galleryTimer = setTimeout(resetGalleryDrag, 200)
}
function navigateGallery(direction) {
  if (direction === 'info') { if (slideshowCompact.value && pictureGesturesEnabled()) showSidebar.value = true; return }
  const advance = () => direction === 'next' ? next() : previous()
  if (!slideshowCompact.value) { advance(); return }
  if (!(direction === 'next' ? canGoNext.value : canGoPrevious.value)) { releaseGallery(null); return }
  // Both pictures share the same translation, so the next photo follows the
  // finger into view and finishes at centre before we change the selection.
  if (!galleryOffset.value) dragGallery(direction === 'next' ? -1 : 1)
  gallerySettling.value = true
  galleryOffset.value = (direction === 'next' ? -1 : 1) * (mediaContainerRef.value?.clientWidth || mediaContainer.value?.clientWidth || 0)
  galleryTimer = setTimeout(() => {
    advance()
    // displayItem may wait on an uncached page/image. Keep the preview in
    // place until that handoff; if it fails, return to the current picture.
    galleryResetTimer = setTimeout(resetGalleryDrag, 1500)
  }, 200)
}
const slideshowSwipe = createSlideshowSwipe({
  reserveGesture: event => slideshowCompact.value && isDrawerEdgeTouch(event),
  canNavigate: () => zoomScale.value <= 1 && !gallerySettling.value,
  navigate: navigateGallery,
  drag: dragGallery,
  release: releaseGallery,
})
function pictureGesturesEnabled() {
  return !isAudio.value && !isText.value && !isLayout.value && !isVector.value && !isSprite.value && !isPackage.value && !isElement.value && !isSet.value && !isGrid.value
}
// Phones: the bar lies along the bottom edge; the vertical pill was a desktop choice.
const controlBarOrientationPref = ref(slideshowCompact.value ? 'horizontal' : (savedSettings.controlBarOrientation ?? 'horizontal'))

// Image strip state (shows items from current dataset)
const showImageStrip = ref(savedSettings.showImageStrip ?? true)
// Phones: a shorter strip, and the info panel overlays instead of taking width.
const STRIP_HEIGHT = slideshowCompact.value ? 74 : 136
// Tile tiers and ring spacing are the shared filmstrip tokens (utils/filmstrip.ts):
// 52px tiles in a 60px row on a phone, 96px tiles in a 104px row elsewhere.
const STRIP_ROW = slideshowCompact.value ? STRIP_TILE.sm + 8 : STRIP_TILE.lg + 8
const SIDEBAR_WIDTH = slideshowCompact.value ? 0 : 384
const focusMode = ref(savedSettings.focusMode ?? false)
// A contact sheet's slideshow on a compact screen starts without the
// filmstrip: the sheet is the overview, and More brings the strip back for
// this slideshow without changing the saved setting.
const sheetSlides = computed(() => props.containerType === 'sheet')
const sheetStripOverride = ref(null)
const stripWanted = computed(() => (slideshowCompact.value && sheetSlides.value) ? (sheetStripOverride.value ?? false) : showImageStrip.value)
function toggleImageStrip() {
  if (slideshowCompact.value && sheetSlides.value) sheetStripOverride.value = !stripWanted.value
  else showImageStrip.value = !showImageStrip.value
}
const currentLabel = computed(() => (isViewingSet.value || isViewingGrid.value || isViewingSource.value)
  ? ''
  : props.itemLabels[displayItem.value?._slideshowItemKey ?? currentPayloadId.value] || '')
const visibleImageStrip = computed(() => stripWanted.value && !focusMode.value && props.showThumbnailStrip && !isViewingGrid.value && !(slideshowCompact.value && compactImmersive.value) && !controlsDeckOpen.value)
// Markers and collections state
const availableMarkers = ref([])
const mediaProjects = ref([])
const mediaCollections = ref([])
const showProjectPicker = ref(false)
const showCollectionPicker = ref(false)
const showExportModal = ref(false)
const nativeShareSupported = supportsNativeShare(desktop.kind)
const nativeShareMediaId = ref(null)
const shareDialog = useShareDialog()
function openShareLink() {
  if (currentPayloadItem.value) shareDialog.open(currentPayloadItem.value)
}
const generationJob = ref(null)

// Chat source state (for "Jump to Chat" feature)
const chatInfo = ref(null)
const chatInfoLoading = ref(false)

// Descendants state (media derived from this item)
const descendants = ref([])
const inspiredDescendants = ref([])

// Randomization state
const shuffledIndices = ref([])
const isRandomized = ref(props.randomized ?? false)

// Set view stack - when viewing inside a set, this takes over the whole slideshow
// Each entry: { items: MediaItem[], title: string, returnToIndex: number }
const setViewStack = ref([])
const setViewIndex = ref(0) // Current index within the set view
const setViewLoading = ref(false)
const isViewingSet = computed(() => setViewStack.value.length > 0)

// Set title editing state
const isEditingSetTitle = ref(false)
const editingSetTitle = ref('')
const setTitleInput = ref(null)
const setTitleContainer = ref(null)
const setTitleContainerWidth = ref(null)

// Set overview data (when viewing SetOverview, before entering set view)
const setOverviewData = ref(null)

// Set overview title editing state
const isEditingSetOverviewTitle = ref(false)
const editingSetOverviewTitle = ref('')
const setOverviewTitleInput = ref(null)
const setOverviewTitleContainer = ref(null)
const setOverviewTitleContainerWidth = ref(null)

// Grid overview data (when viewing GridViewer, before entering grid view)
const gridOverviewData = ref(null)

// Grid overview title editing state
const isEditingGridOverviewTitle = ref(false)
const editingGridOverviewTitle = ref('')
const gridOverviewTitleInput = ref(null)
const gridOverviewTitleContainer = ref(null)
const gridOverviewTitleContainerWidth = ref(null)

// Grid view stack - when viewing a cell in a grid, shows full slideshow features for that cell
// Each entry: { rows, cols, title, cells, cellMap }
const gridViewStack = ref([])
const gridViewRow = ref(0)
const gridViewCol = ref(0)
const gridHeadersExpanded = ref(false)
const isViewingGrid = computed(() => gridViewStack.value.length > 0)

// Grid multi-select state for compare feature
const gridMultiSelectMode = ref(false)
const gridSelectedCells = ref([]) // Array of {row, col, mediaId, fileHash}

// Grid item view title editing state
const isEditingGridTitle = ref(false)
const editingGridTitle = ref('')
const gridTitleInput = ref(null)
const gridTitleContainer = ref(null)
const gridTitleContainerWidth = ref(null)

// Item cache for lazy loading
const itemsCache = ref(new Map())
// Canonical current heads keyed by stable Asset id. This also covers the rare
// fixed-items slideshow, whose readonly prop cannot be patched in place.
const assetHeadOverrides = ref(new Map())
const directItemUpdates = ref(new Map())
const markerUpdateTrigger = ref(0) // Force re-render when markers change
const loadingPages = ref(new Map()) // Maps page number to loading promise
let pageProviderCacheRevision = 0
const displayItem = ref(null) // Item to display (stays visible while loading next)
// The index displayItem was shown for. A new entry on screen records the index
// it arrived at; an insert ahead of it shifts both together.
const displayIndex = ref(null)
const mediaLoaded = ref(false) // Track whether current media has finished loading

// Keep neighboring images decoded in memory at the `screen` tier (2560 px
// long side, never the original). Chromium's immutable HTTP cache already
// avoids a second network transfer; retaining the Image objects also avoids
// paying decode time again when the slideshow swaps. A screen bitmap is about
// 26 MB against 64 MB for a 16 MP original, so ±3 neighbors fit.
const MEDIA_PRELOAD_LIMIT = 6
// Neighbors too small for a `screen` variant preload their originals, on the
// earlier budget: the nearest two. The decoded cache itself is app-wide
// (utils/decodedImageCache), shared with the chat's image viewers.
const ORIGINAL_PRELOAD_LIMIT = 2
// Video warming keeps its earlier, smaller budget: the nearest two neighbors.
const VIDEO_PRELOAD_LIMIT = 2
const WARMED_VIDEO_CACHE_LIMIT = 3
const warmedVideoCache = new Map() // file hash -> preload promise
let mediaPreloadEpoch = 0
let mediaPreloadAbort = null
let mediaPreloadVideoTimer = null
let preloadDirection = 1

function cancelMediaPreloads() {
  mediaPreloadEpoch++
  if (mediaPreloadVideoTimer !== null) {
    clearTimeout(mediaPreloadVideoTimer)
    mediaPreloadVideoTimer = null
  }
  if (mediaPreloadAbort) {
    mediaPreloadAbort.abort()
    mediaPreloadAbort = null
  }
}

// The hero image: thumb (instant, same box) → screen → full/original on zoom.
const heroImageItem = computed(() => {
  const item = displayItem.value
  if (!item?.file_hash || item._placeholder || getMediaType(item) !== 'image') return null
  return item
})
const {
  src: heroProgressiveSrc,
  tier: heroTier,
  upgrading: heroUpgrading,
  requestTier: requestHeroTier,
  prefetchTier: prefetchHeroTier,
} = useProgressiveImage(heroImageItem, {
  loadScreen: (url) => preloadAndDecodeImage(url, { heavy: !url.includes('/variant/') }),
  isWarm: isDecodedImageReady,
})
// An unsaved control change draws over the saved picture until it is kept or dropped.
const controlsPreviewSrc = computed(() => controlsPreviewUrl(displayItem.value))
const controlsSavedSrc = computed(() => heroProgressiveSrc.value || (displayItem.value?.file_hash ? getMediaFileUrl(displayItem.value.file_hash) : ''))
const heroImageSrc = computed(() => controlsPreviewSrc.value || controlsSavedSrc.value)
const heroControls = useScalableControls(displayItem)
// Phones: the controls deck under the picture.
const compactControls = ref(false)
const controlsDeckOpen = computed(() => slideshowCompact.value && compactControls.value && !compactImmersive.value && (heroControls.specs.value.length > 0 || production.hasControls.value))

// Resolves once the hero has left its thumbnail, so neighbor preloads never
// compete with the current slide's own sharp tier.
function heroSharpSettled(timeoutMs = 4000) {
  if (!heroImageItem.value || heroTier.value !== 'thumb') return Promise.resolve()
  return new Promise((resolve) => {
    const timer = setTimeout(done, timeoutMs)
    const stopWatch = watch(heroTier, (tier) => { if (tier !== 'thumb') done() })
    function done() {
      clearTimeout(timer)
      stopWatch()
      resolve()
    }
  })
}

function preloadSmallVideo(fileHash, signal) {
  const cached = warmedVideoCache.get(fileHash)
  if (cached) return cached

  const urls = getMseLoopUrls(fileHash)
  const promise = (async () => {
    // Preparing the manifest may run ffmpeg on the server the first time. Do
    // that ahead of navigation, then fully consume the immutable init/segment
    // responses so the media cache owns the bytes MseLoopPlayback needs.
    const response = await fetch(urls.playback || urls.manifest, { signal })
    if (!response.ok) throw new Error(`video manifest preload failed (${response.status})`)
    const manifest = await response.json()
    if (signal?.aborted) throw new DOMException('Preload cancelled', 'AbortError')
    const parts = manifest.streaming
      ? ['init.mp4', 'segment-0.m4s'].map(part => playbackPartUrl(urls.playback, startupRendition(manifest).id, part))
      : [urls.init, urls.segment]
    const responses = await Promise.all(parts.map(url => fetch(url, { signal })))
    if (responses.some(response => !response.ok)) throw new Error('video segment preload failed')
    await Promise.all(responses.map(response => response.arrayBuffer()))
    return true
  })().catch(() => {
    warmedVideoCache.delete(fileHash)
    return false
  })

  warmedVideoCache.set(fileHash, promise)
  while (warmedVideoCache.size > WARMED_VIDEO_CACHE_LIMIT) {
    warmedVideoCache.delete(warmedVideoCache.keys().next().value)
  }
  return promise
}

// While the hero (full-res main image or video) is loading, throttle thumbnail
// admissions so the filmstrip and any grids underneath don't starve it of
// connections. Skip placeholders, non-hero types, and terminal load errors so
// filmstrip thumbnails never stall waiting for the 30-second safety timer.
const videoElement = ref(null)
const imageLoadFailed = ref(false)
let releaseHeroLoad = null
watch([displayItem, mediaLoaded, imageLoadFailed], ([item, loadedNow, failedNow]) => {
  const kind = item && !item._placeholder ? getMediaType(item) : null
  const heroPending = (kind === 'image' || kind === 'video') && !loadedNow && !failedNow
  if (heroPending && !releaseHeroLoad) {
    releaseHeroLoad = beginHeroLoad()
  } else if (!heroPending && releaseHeroLoad) {
    releaseHeroLoad()
    releaseHeroLoad = null
  }
})
const stripRefreshKey = ref(0) // Force strip remount independently
function compactSetStripItem(index) { return currentSetView.value?.items[index] }
async function compactSetStripPage(page, size) { return currentSetView.value?.items.slice(page * size, (page + 1) * size) ?? [] }
const stripScrollerRef = ref(null) // Reference to HorizontalVirtualScroller for manual refresh

function invalidatePageProviderLoads() {
  if (props.mediaList) return
  pageProviderCacheRevision++
  loadingPages.value = new Map()
}

// Slideshow durations (in seconds)
const DURATIONS = [1, 2, 5, 10, 15, 20, 30, 60]
const currentDurationIndex = ref(savedSettings.durationIndex ?? 3) // Default to 10s
const slideshowTimer = ref(null)

const imageRecoveryRevision = ref(0)
let stopImageRecovery = null
let resumeVideoPending = false
let msePlayback = null
let slideshowViewActive = true
let deactivatedVideoState = null
// Registry wiring: pause on KeepAlive deactivate, tear down on unmount/keyed
// swap (a removed element otherwise keeps playing its audio per spec).
useManagedMediaElement(videoElement)

// --- Video transport (filmstrip scrubber) ---
const showVideoTransport = ref(savedSettings.showVideoTransport ?? true)

function destroyMsePlayback() {
  msePlayback?.destroy()
  msePlayback = null
}

watch(
  [videoElement, () => (displayItem.value && isVideoType(displayItem.value) ? displayItem.value.file_hash : null)],
  ([element, fileHash]) => {
    destroyMsePlayback()
    if (!element || !fileHash || !slideshowViewActive) return

    element.muted = isMuted.value
    element.volume = volume.value
    const playback = new MseLoopPlayback(element, getMseLoopUrls(fileHash), {
      shouldPlay: () => slideshowViewActive && mobileAutoplayAllowed.value,
      onBoundary: () => {
        if (videoAdvanceArmed.value) onVideoEnded()
      },
      onReady: (readyPlayback) => {
        if (msePlayback !== readyPlayback) return
        if (deactivatedVideoState?.fileHash === fileHash) {
          readyPlayback.seekLogical(deactivatedVideoState.logicalTime)
          deactivatedVideoState = null
        }
        videoTransport.duration.value = readyPlayback.duration
        mediaLoaded.value = true
      },
      onError: (error) => {
        if (msePlayback !== playback) return
        // Seamless looping is progressive enhancement. The original file is
        // still a valid playback source when ffmpeg is unavailable, a codec is
        // unsupported by MSE, or preparation otherwise fails.
        console.warn('[SlideshowMode] Seamless video playback failed, using native playback:', error)
        playback.destroy()
        msePlayback = null
        element.src = getMediaFileUrl(fileHash)
        element.loop = false
        if (slideshowViewActive && mobileAutoplayAllowed.value) void element.play().catch(() => {})
      },
      onMaintenanceError: (error) => {
        if (msePlayback === playback) {
          console.warn('[SlideshowMode] Seamless playback buffer maintenance deferred:', error)
        }
      },
    })
    msePlayback = playback
    void playback.start().catch(() => {})
  },
  { flush: 'post' },
)
const controlBar = ref(null)
const overlay = ref(null)
const gridViewerRef = ref(null)

// Cursor hiding state for focus mode
let cursorTimeout = null
const CURSOR_HIDE_DELAY = 3000 // 3 seconds

// Focus mode fades the floating chrome after the same idle delay, like a video
// player: any pointer movement or tap brings it back. Phones have their own
// immersive view, so this is desktop/tablet focus mode only.
const chromeIdle = ref(false)
const chromeAutoHides = computed(() => focusMode.value && !slideshowCompact.value)

// Control bar dragging state
const isDragging = ref(false)
const isHovered = ref(false)
// New profiles start left-aligned and vertically centered in the usable viewer
// area. Null anchors keep that default responsive until the first drag, when
// startDrag captures the visual position and persists ordinary edge anchors.
const CONTROL_BAR_DEFAULT_LEFT = 24
const controlBarEdgeAnchors = ref({
  horizontal: savedSettings.controlBarHorizontalEdge ?? null, // 'left', 'right', or null before first drag
  vertical: savedSettings.controlBarVerticalEdge ?? null, // 'top', 'bottom', or null before first drag
  horizontalDistance: savedSettings.controlBarHorizontalDistance ?? 0,
  verticalDistance: savedSettings.controlBarVerticalDistance ?? 0
})
// The bar is either docked, a full-length band on one edge of the viewing
// area, or floating at its saved anchors in the saved orientation. Dragging
// it into an edge zone docks it there; pulling a docked band off floats it.
const dockEdge = ref(initialDockEdge(savedSettings)) // null while floating
const dockPreview = ref(null) // the edge zone the pointer is in mid-drag
let pendingUndock = false // a docked band was pressed but hasn't lifted off yet
let floatSize = { w: 560, h: 46 } // the pill's size, kept while it shows docked mid-drag
// While dragging inside an edge zone the bar already is that edge's band (and
// the picture makes room), so you see the result before letting go.
const shownDock = computed(() => (isDragging.value && dockPreview.value) ? dockPreview.value : dockEdge.value)
const barDocked = computed(() => !slideshowCompact.value && shownDock.value !== null)
const controlBarOrientation = computed(() => barDocked.value
  ? ((shownDock.value === 'left' || shownDock.value === 'right') ? 'vertical' : 'horizontal')
  : controlBarOrientationPref.value)
const DOCK_BAR_HEIGHT = 48
const TOP_BAND_HEIGHT = 48
function setDock(edge) {
  dockEdge.value = edge
  const settings = loadSettings()
  settings.controlBarDock = edge ?? 'none'
  saveSettings(settings)
}
// A docked band always takes the matte's colors; in full screen it lies over
// the picture as the matte made translucent (.dock-glass), in either theme.
const barColorVars = computed(() => barDocked.value
  ? { '--bar-fg': 'rgb(var(--color-text-tertiary-rgb))', '--bar-hover-fg': 'rgb(var(--color-text-primary-rgb))', '--bar-hover-bg': 'var(--color-overlay-light)', '--bar-strong': 'rgb(var(--color-text-primary-rgb))' }
  : { '--bar-fg': 'rgb(255 255 255 / 0.6)', '--bar-hover-fg': '#fff', '--bar-hover-bg': 'rgb(255 255 255 / 0.1)', '--bar-strong': '#fff' })
const dragStart = ref({ x: 0, y: 0 })
const dragDistance = ref(0)
const preventClick = ref(false)

// Zoom and pan state
const zoomScale = ref(1)
const panX = ref(0)
const panY = ref(0)
const isPanning = ref(false)
const panStart = ref({ x: 0, y: 0 })
const lastPan = ref({ x: 0, y: 0 })
const mediaContainerRef = ref(null)
// Touch pinch state
const touchStartDistance = ref(0)
const touchStartScale = ref(1)
const touchStartCenter = ref({ x: 0, y: 0 })
const isTouchPanning = ref(false)
const lastTouchCenter = ref({ x: 0, y: 0 })

// Container size tracking for checker overlay positioning
const containerSize = ref({ width: 0, height: 0 })
let containerResizeObserver = null

// Whether we have exact image dimensions for precise positioning
const hasExactDimensions = computed(() => {
  const cw = containerSize.value.width
  const ch = containerSize.value.height
  const item = displayItem.value
  const width = currentEditorFrame.value?.canvas.width ?? item?.width
  const height = currentEditorFrame.value?.canvas.height ?? item?.height
  return !!(cw && ch && width && height)
})

// Computed style for image wrapper - positions it exactly where the image renders
const checkerOverlayStyle = computed(() => {
  const cw = containerSize.value.width
  const ch = containerSize.value.height
  const item = displayItem.value

  // Fallback to full container when dimensions not yet known
  if (!hasExactDimensions.value) {
    return {
      width: '100%',
      height: '100%',
      transform: `translate(${panX.value}px, ${panY.value}px) scale(${zoomScale.value})`,
      transformOrigin: 'center center'
    }
  }

  const iw = currentEditorFrame.value?.canvas.width ?? item.width
  const ih = currentEditorFrame.value?.canvas.height ?? item.height
  const containerAspect = cw / ch
  const imageAspect = iw / ih

  let renderW, renderH
  if (imageAspect > containerAspect) {
    // Image is wider - constrained by width
    renderW = cw
    renderH = cw / imageAspect
  } else {
    // Image is taller - constrained by height
    renderH = ch
    renderW = ch * imageAspect
  }

  const left = (cw - renderW) / 2
  const top = (ch - renderH) / 2

  return {
    position: 'absolute',
    left: `${left}px`,
    top: `${top}px`,
    width: `${renderW}px`,
    height: `${renderH}px`,
    transform: `translate(${panX.value}px, ${panY.value}px) scale(${zoomScale.value})`,
    transformOrigin: 'center center'
  }
})

// Source image viewing state - pushes onto a stack so we can go back
const sourceViewStack = ref([]) // Stack of { item, returnToIndex }
const isViewingSource = computed(() => sourceViewStack.value.length > 0)

// What the host adds to the bar (the `context` slot): item state at the start
// beside the markers (part 'start'), its actions at the end (part 'end'). It
// belongs to the host's own items, not to a set, grid cell or source opened
// from one.
const contextShown = computed(() => !!currentItem.value && !isViewingGrid.value && !isViewingSet.value && !isViewingSource.value)
const contextProps = computed(() => ({
  item: currentItem.value,
  index: getActualIndex(currentIndex.value),
  vertical: !slideshowCompact.value && controlBarOrientation.value === 'vertical',
  docked: barDocked.value,
  // A docked band takes the matte's colors; the floating pill is dark glass.
  matte: barDocked.value,
  compact: slideshowCompact.value,
  roomy: slideshowRoomy.value,
  goTo: goToItem,
  showInfo: () => { showSidebar.value = true },
}))
// Phone: the markers get what the host's items and More leave of the bar.
const compactStart = ref(null)
const compactEnd = ref(null)
const compactMarkerRoom = ref(4)
const COMPACT_BUTTON = 44
function measureCompactBar() {
  const bar = controlBar.value
  if (!slideshowCompact.value || !bar) return
  const style = getComputedStyle(bar)
  const inner = bar.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
  const gap = parseFloat(style.columnGap) || 0
  // More, the host's groups and the four gaps between the bar's five items.
  const taken = COMPACT_BUTTON + (compactStart.value?.offsetWidth || 0) + (compactEnd.value?.offsetWidth || 0) + 4 * gap
  // Markers are 44px with 2px between them.
  compactMarkerRoom.value = Math.max(1, Math.floor((inner - taken + 2) / (COMPACT_BUTTON + 2)))
}
let compactBarObserver = null
watch([controlBar, compactStart, compactEnd], els => {
  compactBarObserver?.disconnect()
  compactBarObserver = null
  if (!slideshowCompact.value || typeof ResizeObserver === 'undefined') return
  compactBarObserver = new ResizeObserver(measureCompactBar)
  for (const el of els) if (el) compactBarObserver.observe(el)
  measureCompactBar()
}, { flush: 'post' })
onUnmounted(() => compactBarObserver?.disconnect())
// Go to the host's item at this index of its own order, shuffled or not.
function goToItem(index) {
  goToIndex(getDisplayIndex(index))
}
function handleContextKey(event) {
  if (!props.contextKey || !contextShown.value || !isHostKey(event)) return false
  const done = props.contextKey(event.key, { item: currentItem.value, index: getActualIndex(currentIndex.value), next, goTo: goToItem })
  if (done == null || done === false) return false
  event.preventDefault()
  if (done !== true && chromeAutoHides.value && chromeIdle.value) flashHostWord(typeof done === 'string' ? { text: done } : done)
  return true
}
// Full screen and quiet: the host's word shows where the (faded) bar is.
const hostFlash = ref(null)
let hostFlashTimer = null
function flashHostWord({ text, tone }) {
  const bar = controlBar.value?.getBoundingClientRect()
  const root = overlay.value?.getBoundingClientRect()
  if (!bar || !root) return
  hostFlash.value = { text, tone, at: Date.now(), x: bar.left - root.left + bar.width / 2, y: bar.top - root.top + bar.height / 2 }
  clearTimeout(hostFlashTimer)
  hostFlashTimer = setTimeout(() => { hostFlash.value = null }, 1100)
}
onUnmounted(() => clearTimeout(hostFlashTimer))
// The chrome coming back takes over from the word.
watch(chromeIdle, idle => { if (!idle) hostFlash.value = null })

// Computed
const baseCurrentItem = computed(() => {
  // If items are provided directly (nested slideshow), use those
  if (props.items && props.items.length > 0) {
    return withAssetHeadOverride(props.items[currentIndex.value] || null)
  }

  // If using shared mediaList, get item skipping locally removed ones
  if (props.mediaList) {
    const removedIds = localRemovedIds.value
    const targetIndex = getActualIndex(currentIndex.value)

    // If no removed items, direct lookup
    if (removedIds.size === 0) {
      return withAssetHeadOverride(props.mediaList.getItem(targetIndex) || null)
    }

    // Find the targetIndex-th non-removed item
    let actualIndex = 0
    let validCount = 0
    while (validCount <= targetIndex) {
      const item = props.mediaList.getItem(actualIndex)
      if (!item) return null

      if (!removedIds.has(itemIdentity(item))) {
        if (validCount === targetIndex) {
          return withAssetHeadOverride(item)
        }
        validCount++
      }
      actualIndex++
    }
    return null
  }

  // Otherwise use local items cache from pageProvider
  // Need to skip locally removed items similar to mediaList path
  const removedIds = localRemovedIds.value
  const targetIndex = getActualIndex(currentIndex.value)

  // If no removed items, direct lookup
  if (removedIds.size === 0) {
    return withAssetHeadOverride(itemsCache.value.get(targetIndex) || null)
  }

  // Find the targetIndex-th non-removed item in the cache
  let actualIndex = 0
  let validCount = 0
  const maxCacheIndex = Math.max(...itemsCache.value.keys(), -1)

  while (actualIndex <= maxCacheIndex + removedIds.size) {
    const item = itemsCache.value.get(actualIndex)
    if (item && !removedIds.has(itemIdentity(item))) {
      if (validCount === targetIndex) return withAssetHeadOverride(item)
      validCount++
    }
    actualIndex++
  }
  return null
})

function withAssetHeadOverride(item) {
  if (!item) return item
  // An exact version (a Tool View result saved as a version) keeps its own payload.
  const head = hasAssetIdentity(item) && !item._exactPayload ? assetHeadOverrides.value.get(assetIdOf(item)) : null
  const resolved = head ? { ...item, ...head } : item
  const updates = props.items && directItemUpdates.value.get(itemPayloadId(resolved))
  return updates ? { ...resolved, ...updates } : resolved
}

// currentItem respects view stacks - shows appropriate item based on context
const currentItem = computed(() => {
  // Grid view takes precedence - show current cell's resolved item
  if (isViewingGrid.value && currentGridView.value) {
    const cell = getGridCellContent(gridViewRow.value, gridViewCol.value)
    return cell?.resolved || null
  }
  // Set view - show current set item
  if (isViewingSet.value && currentSetView.value) {
    return currentSetView.value.items[setViewIndex.value] || null
  }
  // Source view - show source item
  if (sourceViewStack.value.length > 0) {
    return sourceViewStack.value[sourceViewStack.value.length - 1].item
  }
  // ToolView live generation keeps the visible media pinned while the provider
  // list prepends underneath it. In that mode, consumers of currentItem should
  // see the same item as the actual media element, not the moving index target.
  if (props.autoAdvanceOnNew && displayItem.value) {
    return displayItem.value
  }
  // The media stays visible while a provider reloads or remaps its cache. Keep
  // its info and actions available for that same interval, too. Only while the
  // screen still shows the entry at this index: after ←/→ it keeps showing the
  // one just left until the next loads, and delete, markers and the menu must
  // never act on that one.
  if (baseCurrentItem.value) return baseCurrentItem.value
  return displayItem.value && displayIndex.value === currentIndex.value ? displayItem.value : null
})
const currentAssetId = computed(() => (
  currentItem.value && hasAssetIdentity(currentItem.value)
    ? assetIdOf(currentItem.value)
    : null
))
const currentPayloadId = computed(() => mediaIdOf(currentItem.value || {}))
const currentPayloadItem = computed(() => (
  currentItem.value && currentPayloadId.value
    ? {
        ...currentItem.value,
        id: currentPayloadId.value,
      }
    : null
))

// Leaving the editor starts autosave asynchronously. During that short window
// the durable Asset head is still the previous Revision, but the KeepAlive'd
// editor already owns the exact pixels the person expects to see. Copy those
// full-resolution pixels into the slideshow until the commit lands; then the
// canonical file projection takes over.
const currentEditorFrame = computed(() => {
  const assetId = currentAssetId.value
  if (!assetId || isViewingSource.value) return null
  if (!dirtyEditorAssets.value.has(String(assetId))) return null
  return editorLiveFrame(assetId) ?? null
})
const liveEditorCanvasElement = ref(null)

watch(
  [currentEditorFrame, liveEditorCanvasElement],
  ([frame, target]) => {
    if (!frame?.canvas || !target) return
    target.width = frame.canvas.width
    target.height = frame.canvas.height
    target.getContext('2d').drawImage(frame.canvas, 0, 0)
    mediaLoaded.value = true
  },
  { flush: 'post', immediate: true },
)

// Set when exporting a specific asset version; otherwise the modal targets the
// payload on screen.
const exportTargetOverride = ref(null)

const exportTargetIds = computed(() => {
  if (exportTargetOverride.value) return [exportTargetOverride.value.id]
  return currentPayloadId.value ? [currentPayloadId.value] : []
})

const exportTargetItems = computed(() => {
  if (exportTargetOverride.value) return [exportTargetOverride.value]
  return currentPayloadItem.value ? [currentPayloadItem.value] : []
})

function itemIdentity(item) {
  return item ? assetIdOf(item) : null
}

function itemPayloadId(item) {
  return item ? mediaIdOf(item) : null
}

// useSlideshow hands mediaList through a reactive() store, which unwraps its
// refs; BrowseGridView's inline slideshow passes the raw composable. Accept both.
function mediaListCache() {
  return unref(props.mediaList?.itemsCache) || new Map()
}
const isCurrentItemTrashed = computed(() => {
  return currentItem.value?.deleted_at != null
})
const currentDuration = computed(() => DURATIONS[currentDurationIndex.value])
const isVideo = computed(() => {
  // Use displayItem (not currentItem) to prevent video restart when currentItem
  // temporarily becomes null during reactive updates (cache changes, etc.)
  if (!displayItem.value) return false
  return isVideoType(displayItem.value)
})

const isAudio = computed(() => {
  if (!displayItem.value) return false
  return isAudioType(displayItem.value)
})

const isText = computed(() => {
  if (!displayItem.value) return false
  return displayItem.value.file_format?.toLowerCase() === 'md'
})

const isSet = computed(() => {
  if (!displayItem.value) return false
  return displayItem.value.file_format?.toLowerCase() === 'stimmaset.json'
})

const isGrid = computed(() => {
  if (!displayItem.value) return false
  return displayItem.value.file_format?.toLowerCase() === 'stimmagrid.json'
})

const isLayout = computed(() => {
  if (!displayItem.value) return false
  return isLayoutType(displayItem.value)
})

const isVector = computed(() => {
  if (!displayItem.value) return false
  return isVectorType(displayItem.value)
})

const isSprite = computed(() => {
  if (!displayItem.value) return false
  return isSpriteType(displayItem.value)
})

const isPackage = computed(() => {
  if (!displayItem.value) return false
  return isPackageType(displayItem.value)
})

const isSheet = computed(() => !!displayItem.value && getMediaType(displayItem.value) === 'sheet')
const isElement = computed(() => !!displayItem.value && isElementType(displayItem.value))

const packageTitle = computed(() => {
  const item = currentItem.value
  if (!item) return ''
  return item.asset_title || item.title || (item.original_filename || '').replace(/\.stimmapackage$/i, '') || 'Package'
})

// Package exports (ZIP of the bundle, or the PDF) — the same
// endpoint the artifact viewer uses, so both surfaces stay in step.
const { downloadFromResponse } = useDesktopDownload()
const downloadingPackage = ref(false)
async function downloadPackage(format) {
  const mediaId = currentPayloadId.value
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

// A rebuild commits a new revision of the same Asset; pull the head so the
// slideshow's own projection (title, revision count, thumbnail) catches up.
function handlePackageRebuilt() {
  const assetId = itemIdentity(displayItem.value)
  if (assetId) void refreshAssetHead(assetId, { force: true })
}

// Navigation availability (handles set view mode)
const canGoPrevious = computed(() => {
  if (isViewingSet.value) {
    return setViewIndex.value > 0
  }
  return currentIndex.value > 0
})

const canGoNext = computed(() => {
  if (isViewingSet.value) {
    return setViewIndex.value < currentSetView.value.items.length - 1
  }
  return currentIndex.value < localTotalCount.value - 1
})

const isStructured = computed(() => {
  if (!displayItem.value) return false
  return isStructuredType(displayItem.value)
})

const currentMediaType = computed(() => {
  if (!displayItem.value) return 'image'
  return getMediaType(displayItem.value)
})

const canSendToGenerate = computed(() => {
  if (!currentItem.value) return false
  return !!(currentItem.value.generation_metadata || currentItem.value.raw_metadata)
})

const hasRawMetadata = computed(() => {
  if (!currentItem.value) return false
  return !!(currentItem.value.raw_metadata && !currentItem.value.generation_metadata)
})

// Update displayItem when currentItem changes (but only if it's ready)
// Resolve the metadata-embedded drag snapshot for the shown item up front, so
// the control-strip "drag out" handle (and ⌥-drag) can start the native drag
// synchronously from cache. Embedding inline during dragstart awaits a
// round-trip that outlives the mouse gesture and crashes the macOS drag plugin.
watch([currentItem, isDesktop], ([newItem]) => {
  const mediaId = itemPayloadId(newItem)
  if (isDesktop.value && mediaId != null && newItem.file_path) {
    prewarmDragSnapshot(mediaId)
  }
}, { immediate: true })

watch(currentItem, (newItem) => {
  console.log('[SlideshowDebug] current_item_watch', {
    newItemId: newItem?.id,
    file_format: newItem?.file_format,
    file_hash: newItem?.file_hash,
    isAtomicTransition: isAtomicTransition.value
  })

  // Skip during atomic transitions - we'll set displayItem manually
  if (isAtomicTransition.value) return

  // Lock the on-screen image unless a non-live slideshow is accepting an index
  // change. In live ToolView mode, currentItem itself resolves to displayItem, so
  // arrivals cannot flow through this watcher and must use the queued stepper.
  // In generate-forever mode the underlying list mutates constantly as new images
  // arrive; index/cache churn (arrival pins, page refetches, drift correction) must
  // never swap the display. Blessed display changes bypass this watcher entirely:
  // user navigation lands via the baseCurrentItem accept path / stepFromAnchor, and
  // follow catch-up steps via performFollowStep (isAtomicTransition).
  if (
    props.autoAdvanceOnNew &&
    !(followStream.value && currentIndex.value === 0) &&
    currentMediaId.value != null &&
    itemIdentity(newItem) !== currentMediaId.value
  ) {
    console.log(`[SlideshowDebug] display_item_locked itemId=${newItem?.id} pinned=${currentMediaId.value}`)
    return
  }

  // Metadata edits and refreshed projections keep the same media element.
  // Publish their new fields without clearing mediaLoaded: an unchanged src
  // will not emit another load event to clear that loading state.
  if (
    newItem && displayItem.value &&
    itemIdentity(newItem) === itemIdentity(displayItem.value) &&
    newItem.file_hash === displayItem.value.file_hash
  ) {
    displayItem.value = newItem
    return
  }

  // Accept items with file_hash, _placeholder flag, or valid id (for structured media)
  if (newItem && (newItem.file_hash || newItem._placeholder || newItem.id)) {
    console.log(`[SlideshowDebug] display_item_set_watch itemId=${newItem?.id} hasHash=${!!newItem?.file_hash}`)
    mediaLoaded.value = false // Reset loading state for new media
    displayItem.value = newItem
    // Preload drag preview thumbnail for faster drag start
    if (newItem.file_hash) {
      preloadDragPreview(getThumbnailUrl(newItem.file_hash, 128))
    }
  }
}, { immediate: true })

// Blessed display write for user-navigation acceptance. The currentItem watcher
// above locks all unblessed identity changes, so navigation must set the screen
// explicitly. Mirrors the watcher's display-set, including the same-id+hash skip
// so a re-fetched instance of the already-shown item doesn't flash a reload.
function applyDisplayItem(newItem) {
  if (!newItem || (!newItem.file_hash && !newItem._placeholder && !newItem.id)) return
  if (
    displayItem.value &&
    itemIdentity(newItem) === itemIdentity(displayItem.value) &&
    newItem.file_hash === displayItem.value.file_hash
  ) {
    displayItem.value = newItem
    return
  }
  mediaLoaded.value = false
  displayItem.value = newItem
  if (newItem.file_hash) preloadDragPreview(getThumbnailUrl(newItem.file_hash, 128))
}

watch(displayItem, (next, previous) => {
  if (!next) {
    displayIndex.value = null
    cancelMediaPreloads()
  } else if (!previous || itemIdentity(next) !== itemIdentity(previous) || getLiveItemKey(next) !== getLiveItemKey(previous)) {
    displayIndex.value = currentIndex.value
    // Abort speculative preloads whenever the displayed media changes
    // (including stepping inside a set, where outer currentIndex stays fixed).
    cancelMediaPreloads()
  }
}, { flush: 'sync', immediate: true })

function applyMediaPatchToLocalState(mediaId, updates) {
  if (!mediaId || !updates || Object.keys(updates).length === 0) return

  // Head projections win over page/shared caches when resolving currentItem.
  // Patch them too, or the successful edit is hidden by the old snapshot.
  for (const [assetId, head] of assetHeadOverrides.value) {
    if (itemPayloadId(head) === mediaId) {
      assetHeadOverrides.value.set(assetId, { ...head, ...updates })
    }
  }

  // Nested slideshows may receive readonly items instead of an owned cache.
  // Keep their edits locally without mutating the parent's props.
  if (props.items) {
    directItemUpdates.value.set(mediaId, {
      ...directItemUpdates.value.get(mediaId),
      ...updates,
    })
  }

  let cacheChanged = false
  const newCache = new Map(itemsCache.value)
  for (const [index, item] of itemsCache.value.entries()) {
    if (itemPayloadId(item) === mediaId) {
      newCache.set(index, { ...item, ...updates })
      cacheChanged = true
    }
  }
  if (cacheChanged) {
    itemsCache.value = newCache
  }

  if (props.mediaList?.updateItem) {
    // A response can arrive after navigation. Match payload ids to browser
    // identities in the cache; the two id namespaces are independent.
    for (const item of mediaListCache().values()) {
      if (itemPayloadId(item) === mediaId) {
        props.mediaList.updateItem(itemIdentity(item), updates)
      }
    }
  }

  if (itemPayloadId(displayItem.value) === mediaId) {
    displayItem.value = { ...displayItem.value, ...updates }
  }

  for (const stackEntry of sourceViewStack.value) {
    if (itemPayloadId(stackEntry.item) === mediaId) {
      stackEntry.item = { ...stackEntry.item, ...updates }
    }
  }

  // Set and grid sub-views resolve currentItem from their own item arrays / cell
  // maps, which none of the stores above cover. Without patching them, toggling a
  // marker/tag while inside a set or grid updates the backend and the display item
  // but leaves the info panel + control strip reading the stale sub-view projection
  // (both marker UIs read currentItem.markers).
  for (const stackEntry of setViewStack.value) {
    if (!stackEntry.items) continue
    for (let i = 0; i < stackEntry.items.length; i++) {
      if (itemPayloadId(stackEntry.items[i]) === mediaId) {
        stackEntry.items[i] = { ...stackEntry.items[i], ...updates }
      }
    }
  }

  for (const stackEntry of gridViewStack.value) {
    const cellMap = stackEntry.cellMap
    if (!cellMap) continue
    for (const [key, cell] of cellMap.entries()) {
      if (cell?.resolved && itemPayloadId(cell.resolved) === mediaId) {
        cellMap.set(key, { ...cell, resolved: { ...cell.resolved, ...updates } })
      }
    }
  }
}

// An Asset keeps the same browser identity when its current Revision advances.
// Every slideshow entry point can therefore hand us a perfectly valid but old
// projection. Reconcile the projection here, at the shared display boundary,
// instead of relying on each parent view to invalidate its own cache correctly.
const reconciledAssetHeads = new Map()
const assetHeadRefreshTokens = new Map()

function applyAssetHeadToLocalState(assetId, projection) {
  if (!assetId || !projection) return
  const normalized = normalizeAssetHead(assetId, projection)
  directItemUpdates.value.delete(itemPayloadId(normalized))
  reconciledAssetHeads.set(assetId, assetHeadSignature(normalized))
  assetHeadOverrides.value = new Map(assetHeadOverrides.value).set(assetId, normalized)
  invalidateMetadataCache(assetId)

  const replaced = replaceAssetHeadInCache(itemsCache.value, assetId, normalized)
  if (replaced !== itemsCache.value) itemsCache.value = replaced

  props.mediaList?.updateItem?.(assetId, normalized)

  // Set and grid members can be weak Asset links. Their resolved projection
  // should advance too; exact historical versions use sourceViewStack and are
  // intentionally excluded below.
  setViewStack.value = setViewStack.value.map(entry => ({
    ...entry,
    items: entry.items.map(item => (
      itemIdentity(item) === assetId ? { ...item, ...normalized } : item
    )),
  }))
  gridViewStack.value = gridViewStack.value.map(entry => {
    const cellMap = new Map(entry.cellMap)
    let changed = false
    for (const [key, cell] of cellMap.entries()) {
      if (itemIdentity(cell?.resolved) !== assetId) continue
      cellMap.set(key, { ...cell, resolved: { ...cell.resolved, ...normalized } })
      changed = true
    }
    return changed ? { ...entry, cellMap } : entry
  })

  // pageProvider and mediaList caches now drive currentItem. A direct display
  // write closes the remaining frame between that reactive update and Vue's
  // watcher, and also covers a slideshow backed by a fixed `items` prop.
  if (!isViewingSource.value && itemIdentity(currentItem.value) === assetId && !currentItem.value._exactPayload) {
    applyDisplayItem({ ...currentItem.value, ...normalized })
  }
}

async function refreshAssetHead(assetId, { force = false } = {}) {
  if (!assetId) return
  const shown = !isViewingSource.value && itemIdentity(currentItem.value) === assetId
    ? currentItem.value
    : null
  const shownSignature = assetHeadSignature(shown)
  if (!force && shownSignature && reconciledAssetHeads.get(assetId) === shownSignature) return

  const token = (assetHeadRefreshTokens.get(assetId) || 0) + 1
  assetHeadRefreshTokens.set(assetId, token)
  try {
    const projection = await getAssetBrowserItem(assetId, props.isTrashView)
    if (assetHeadRefreshTokens.get(assetId) !== token) return
    applyAssetHeadToLocalState(assetId, projection)
  } catch (error) {
    // A slide can disappear or move to Trash between navigation and this
    // read. Existing lifecycle handlers own that transition.
    console.warn(`[SlideshowMode] Could not refresh Asset ${assetId} head:`, error)
  }
}

// A save answers before the socket does; follow it at once.
const stopControlsSaved = onControlsSaved((saved) => {
  if (saved?.as_new_asset) return
  sourceViewStack.value = []
  handleAssetCurrentRevisionChanged({ asset_id: saved.asset_id, media_id: saved.media_id })
})
onUnmounted(stopControlsSaved)

function handleAssetCurrentRevisionChanged(data) {
  const assetId = Number(data?.asset_id ?? data?.asset?.asset_id ?? data?.asset?.id)
  if (!assetId) return
  followContainerRevision(assetId, Number(data?.media_id ?? data?.asset?.media_id) || null)
  const isKnown = itemIdentity(currentItem.value) === assetId
    || itemIdentity(displayItem.value) === assetId
    || props.mediaList?.findIndex?.(assetId) >= 0
    || [...itemsCache.value.values()].some(item => itemIdentity(item) === assetId)
  if (!isKnown) return
  if (data?.asset) {
    // Revision restore already sends the complete browser projection.
    const token = (assetHeadRefreshTokens.get(assetId) || 0) + 1
    assetHeadRefreshTokens.set(assetId, token)
    applyAssetHeadToLocalState(assetId, data.asset)
    return
  }
  // Editor saves and agent revisions currently send ids only.
  void refreshAssetHead(assetId, { force: true })
}

watch(
  () => {
    if (isViewingSource.value || !currentItem.value || !hasAssetIdentity(currentItem.value) || currentItem.value._exactPayload) return null
    return [
      assetIdOf(currentItem.value),
      currentItem.value.revision_id,
      mediaIdOf(currentItem.value),
      currentItem.value.file_hash,
    ]
  },
  (head) => {
    const assetId = Number(head?.[0])
    if (assetId) void refreshAssetHead(assetId)
  },
  { immediate: true },
)

function mediaUpdatePatch(fields = [], media = {}) {
  const patch = {}
  if (fields.includes('prompt') || fields.includes('metadata')) {
    Object.assign(patch, media)
  }
  if (fields.includes('markers')) {
    patch.markers = media.markers || []
  }
  if (fields.includes('tags')) {
    patch.tags = media.tags || []
  }
  return patch
}

// Single re-arm point: whenever the actually-displayed item changes identity
// (user navigation, a follow-step, a play-step, or initial load), stamp when it
// was shown, reset zoom for the new image, and (re)arm the advance scheduler for
// the new item. Pins (arrival-driven currentIndex++) do NOT change displayItem's
// id, so they never reset zoom or restart the dwell clock here.
watch(() => itemIdentity(displayItem.value), (newId, oldId) => {
  if (newId == null || newId === oldId) return
  if (gallerySettling.value && galleryPreview.value && itemIdentity(galleryPreview.value) === newId) {
    galleryHandoff.value = true
    galleryOffset.value = 0
  } else {
    resetGalleryDrag()
  }
  slideshowDwell.shown()
  resetZoom()
  scheduleAdvance()
})

// No auto-enter for sets - they behave like all other media types.
// Users see the set cover and can interact with it (markers, tags, etc).
// Click "View Set" button to enter and browse contents.

const controlBarStyle = computed(() => {
  if (slideshowCompact.value) {
    const stripOffset = (showImageStrip.value && !focusMode.value) ? STRIP_HEIGHT : 0
    return {
      left: '50%',
      transform: 'translateX(-50%)',
      bottom: `calc(${stripOffset + 8}px + ${showImageStrip.value ? '0px' : 'var(--safe-bottom, 0px)'})`,
      maxWidth: 'calc(100% - 16px)',
    }
  }
  if (barDocked.value) return dockBandStyle(shownDock.value)
  const anchors = controlBarEdgeAnchors.value
  // In focus mode, treat sidebar as if it's not there
  const sidebarWidth = ((showSidebar.value && !focusMode.value) ? SIDEBAR_WIDTH : 0)
  // Account for image strip height when visible
  const relatedStripOffset = (showImageStrip.value && !focusMode.value) ? STRIP_HEIGHT : 0

  // If we have saved edge anchors, calculate position from edges
  if (anchors.horizontal !== null && anchors.vertical !== null) {
    const style = {}

    // Clamp distances to non-negative. A stale/corrupt persisted value
    // (e.g. from dragging the bar underneath the sidebar/strip before that
    // was prevented) could otherwise push the bar off-screen with no way
    // to get it back short of clearing localStorage.
    const horizontalDistance = Math.max(0, anchors.horizontalDistance)
    const verticalDistance = Math.max(0, anchors.verticalDistance)

    // Calculate horizontal position
    if (anchors.horizontal === 'left') {
      // When anchored to left, no sidebar adjustment needed (sidebar is on right)
      style.left = `${horizontalDistance}px`
      style.right = 'auto'
    } else {
      // When anchored to right, account for sidebar on right
      style.right = `${sidebarWidth + horizontalDistance}px`
      style.left = 'auto'
    }

    // Calculate vertical position
    if (anchors.vertical === 'top') {
      style.top = `${verticalDistance}px`
      style.bottom = 'auto'
    } else {
      // When anchored to bottom, account for related strip
      style.bottom = `${verticalDistance + relatedStripOffset}px`
      style.top = 'auto'
    }

    style.transform = 'none'
    return style
  }

  // Default for profiles without a saved position: stay at the left edge and
  // center vertically in the usable viewer area above the thumbnail strip.
  return {
    left: `${CONTROL_BAR_DEFAULT_LEFT}px`,
    right: 'auto',
    top: `calc((100% - ${relatedStripOffset}px) / 2)`,
    bottom: 'auto',
    transform: 'translateY(-50%)'
  }
})

// A docked band runs the full length of its edge of the viewing area. Top sits
// under the top band; in full screen it takes the top edge itself, stopping
// short of the close button, and the right band starts below that button.
function dockBandStyle(edge) {
  const side = (showSidebar.value && !focusMode.value) ? SIDEBAR_WIDTH : 0
  const strip = visibleImageStrip.value ? STRIP_HEIGHT : 0
  const top = focusMode.value ? 0 : TOP_BAND_HEIGHT
  const band = `${DOCK_BAR_HEIGHT}px`
  if (edge === 'top') return { left: '0px', right: `${side + (focusMode.value ? 56 : 0)}px`, top: `${top}px`, bottom: 'auto', height: band, transform: 'none' }
  if (edge === 'left') return { left: '0px', right: 'auto', top: `${top}px`, bottom: `${strip}px`, width: band, transform: 'none' }
  if (edge === 'right') return { left: 'auto', right: `${side}px`, top: `${focusMode.value ? 56 : top}px`, bottom: `${strip}px`, width: band, transform: 'none' }
  return { left: '0px', right: `${side}px`, top: 'auto', bottom: `${strip}px`, height: band, transform: 'none' }
}

// The picture makes room for a docked band in normal view. Full screen is
// edge to edge: nothing reserves space and a docked band overlays the picture.
const mediaMargins = computed(() => {
  if (slideshowCompact.value) return { marginBottom: '0px', marginTop: '0px', paddingTop: '0px' }
  if (focusMode.value) return { marginTop: '0px', marginBottom: '0px', marginLeft: '0px', marginRight: '0px', paddingTop: '0px' }
  const edge = barDocked.value ? shownDock.value : null
  return {
    marginTop: `${TOP_BAND_HEIGHT + (edge === 'top' ? DOCK_BAR_HEIGHT : 0)}px`,
    marginBottom: `${(visibleImageStrip.value ? STRIP_HEIGHT : 0) + (edge === 'bottom' ? DOCK_BAR_HEIGHT : 0)}px`,
    marginLeft: edge === 'left' ? `${DOCK_BAR_HEIGHT}px` : '0px',
    marginRight: edge === 'right' ? `${DOCK_BAR_HEIGHT}px` : '0px',
    paddingTop: '0px',
  }
})

// Full screen reserves nothing for the title, the drag region or a docked band,
// so the grid's toggles step aside for them.
const gridTogglesInset = computed(() => {
  if (slideshowCompact.value) return compactImmersive.value ? { marginTop: 'calc(var(--safe-top, 0px) + 56px)' } : undefined
  if (!focusMode.value) return undefined
  const edge = barDocked.value ? shownDock.value : null
  return {
    marginTop: `${TOP_BAND_HEIGHT}px`, // a band docked on top is as tall
    marginLeft: edge === 'left' ? `${DOCK_BAR_HEIGHT}px` : '0px',
    marginRight: edge === 'right' ? `${DOCK_BAR_HEIGHT}px` : '0px',
  }
})

// Video transport bar: centered over the media area (sidebar-aware) and lifted
// above the image strip and a bottom band (also in full screen, where the band
// overlays the picture). A floating bar gets no reserved space.
const transportBarStyle = computed(() => {
  const sidebarWidth = ((showSidebar.value && !focusMode.value) ? SIDEBAR_WIDTH : 0)
  const relatedStripOffset = (showImageStrip.value && !focusMode.value) ? STRIP_HEIGHT : 0
  return {
    left: `calc((100% - ${sidebarWidth}px) / 2)`,
    transform: 'translateX(-50%)',
    bottom: `${relatedStripOffset + (barDocked.value && shownDock.value === 'bottom' ? DOCK_BAR_HEIGHT : 0) + 24}px`,
    maxWidth: `calc((100% - ${sidebarWidth}px) * 0.75)`
  }
})

// Watch currentIndex and emit updates for URL state.
// NOTE: arrival-driven pins (currentIndex++) also fire this watcher, so the
// view-disrupting side-effects below are gated to genuine USER navigation —
// otherwise every new image would exit an open set / clear overviews / etc.
// Zoom reset now lives on the displayItem identity watch above (only on a real
// image change, not on a pin). isUserNavigating is still true here because this
// watcher is registered before the baseCurrentItem watcher that clears it.
watch(currentIndex, (newIndex) => {
  emit('update:index', newIndex)

  if (!isUserNavigating.value) return

  // Exit set view mode when navigating to a different item in the main slideshow
  if (isViewingSet.value) {
    exitSetView()
  }
  // Reset grid multi-select mode when navigating to a different item
  if (gridMultiSelectMode.value) {
    gridMultiSelectMode.value = false
    gridSelectedCells.value = []
  }
  // Clear overview data when navigating away
  setOverviewData.value = null
  gridOverviewData.value = null
})

// Track currentMediaId from baseCurrentItem - updates when we navigate or item loads
// Also detects index drift (when items shift due to prepend/remove) and corrects it
watch(baseCurrentItem, (newItem) => {
  const newIdentity = itemIdentity(newItem)
  if (newIdentity) {
    // If user is navigating, always accept the new item
    if (isUserNavigating.value) {
      isUserNavigating.value = false
      // Backstop for the synchronous followStream set in the nav functions. This
      // may only DISABLE follow (the index moved off 0 while the nav was pending,
      // e.g. an arrival pinned it) — enabling follow happens exclusively in the
      // nav functions, from an explicit user landing on the newest item. Async
      // drift must never be able to turn auto-advance back on.
      if (currentIndex.value !== 0) followStream.value = false
      console.log(`[SlideshowMode] User navigation: setting currentMediaId = ${newIdentity} followStream=${followStream.value}`)
      currentMediaId.value = newIdentity
      emit('update:currentMediaId', newIdentity)
      // The currentItem watcher locks unblessed changes, so land the navigation
      // on the screen explicitly.
      applyDisplayItem(newItem)
      return
    }

    // If we have a tracked ID and the new item doesn't match, indices have shifted (drift)
    // Recalculate the correct index instead of accepting the wrong item.
    if (currentMediaId.value && newIdentity !== currentMediaId.value) {
      if (props.mediaList) {
        // mediaList path (browse / flow views) - original behavior, unchanged.
        // Special case: if we're at index 0 (viewing newest), accept the new item
        // This lets users "follow" the newest image as new ones are generated
        if (currentIndex.value === 0) {
          console.log(`[SlideshowMode] At index 0, accepting new newest item ${newIdentity} (was tracking ${currentMediaId.value})`)
          // Fall through to accept the new item
        } else {
          const correctIndex = props.mediaList.findIndex(currentMediaId.value)
          if (correctIndex >= 0 && correctIndex !== currentIndex.value) {
            console.log(`[SlideshowMode] Index drift detected! Item at index ${currentIndex.value} is ${newIdentity}, but we want ${currentMediaId.value} which is now at ${correctIndex}`)
            currentIndex.value = correctIndex
            return // Don't update currentMediaId - we corrected the index instead
          }
          // If we couldn't find our tracked item, it was probably deleted - accept the new item
          console.log(`[SlideshowMode] Tracked item ${currentMediaId.value} not found in list, accepting new item ${newIdentity}`)
        }
      } else if (props.autoAdvanceOnNew) {
        // pageProvider generate-forever path (ToolView): no mediaList, so locate the
        // pinned item by scanning itemsCache and correct the index instead of accepting
        // the wrong item. This protects against the list shifting under us as new images
        // stream in. Other pageProvider views (no autoAdvanceOnNew) keep original behavior
        // (no drift handling) by falling through.
        // Only "snap to newest" when actually caught up and no queued arrival is
        // draining. While following with a queue we are pinned to a specific older
        // item just like browse mode, so fall through to the scan-and-correct path
        // to keep tracking it; otherwise drift would yank us to the newest. The
        // stepper updates currentMediaId itself, so its decrements never reach here.
        if (followStream.value && currentIndex.value === 0 && liveAdvanceQueue.value.length === 0) {
          console.log(`[SlideshowMode] Caught up at index 0, accepting new newest item ${newIdentity} (was tracking ${currentMediaId.value})`)
          // Fall through to accept the new item
        } else {
          let correctIndex = -1
          for (const [index, item] of itemsCache.value.entries()) {
            if (item && itemIdentity(item) === currentMediaId.value) {
              correctIndex = index
              break
            }
          }
          if (correctIndex >= 0 && correctIndex !== currentIndex.value) {
            console.log(`[SlideshowMode] Index drift detected (pageProvider)! want ${currentMediaId.value} now at ${correctIndex}, currentIndex=${currentIndex.value}`)
            currentIndex.value = correctIndex
            return // Don't update currentMediaId - we corrected the index instead
          }
          if (correctIndex < 0) {
            // Not in cache yet. Keep the display pinned by ID (the displayItem lock
            // handles the screen); do not accept the wrong item.
            console.log(`[SlideshowMode] Tracked item ${currentMediaId.value} not in cache; keeping pinned, ignoring ${newIdentity}`)
            return
          }
        }
      }
      // else: other pageProvider views - fall through to accept (original behavior)
    }

    // Normal case: update currentMediaId to match current item
    console.log(`[SlideshowMode] Setting currentMediaId = ${newIdentity} (was ${currentMediaId.value})`)
    currentMediaId.value = newIdentity
    emit('update:currentMediaId', newIdentity)
    if (props.autoAdvanceOnNew && followStream.value && currentIndex.value === 0 && liveAdvanceQueue.value.length === 0) {
      applyDisplayItem(newItem)
    }
  }
}, { immediate: true })

// Seeded random number generator (mulberry32)
function seededRandom(seed) {
  return function() {
    seed = (seed + 0x6D2B79F5) | 0
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

// Create shuffled indices array using Fisher-Yates with seeded random
function createShuffledIndices(count, seed) {
  const rng = seededRandom(seed)
  const indices = Array.from({ length: count }, (_, i) => i)

  for (let i = indices.length - 1; i > 0; i--) {
    const j = Math.floor(rng() * (i + 1));
    [indices[i], indices[j]] = [indices[j], indices[i]]
  }

  return indices
}

// Get actual index (maps display position to actual item index)
function getActualIndex(displayIndex) {
  if (isRandomized.value && shuffledIndices.value.length > 0) {
    // Clamp displayIndex to valid range to prevent accessing undefined indices
    const clampedIndex = Math.max(0, Math.min(displayIndex, shuffledIndices.value.length - 1))
    return shuffledIndices.value[clampedIndex] ?? displayIndex
  }
  return displayIndex
}

// Get display index from actual index
function getDisplayIndex(actualIndex) {
  if (isRandomized.value && shuffledIndices.value.length > 0) {
    return shuffledIndices.value.indexOf(actualIndex)
  }
  return actualIndex
}

// Base page provider that works with either mediaList or pageProvider
const basePageProviderForStrip = computed(() => {
  if (props.mediaList) {
    // Create a page provider that uses the shared mediaList
    return async (pageNumber, pageSize) => {
      const items = await props.mediaList.loadPage(pageNumber, pageSize)
      return items
    }
  }
  return props.pageProvider
})

// Page provider for strip that respects shuffle order
const stripPageProvider = computed(() => {
  if (!isRandomized.value || !shuffledIndices.value.length) {
    return basePageProviderForStrip.value
  }

  // Return a wrapper that translates display indices to actual indices
  return async (chunkNum, chunkSize) => {
    const startDisplayIndex = chunkNum * chunkSize
    const endDisplayIndex = Math.min(startDisplayIndex + chunkSize, localTotalCount.value)

    // For each display index, get the actual index
    const actualIndices = []
    for (let i = startDisplayIndex; i < endDisplayIndex; i++) {
      const actualIdx = shuffledIndices.value[i]
      // Skip if index is out of bounds (can happen during count transitions)
      if (actualIdx === undefined) continue
      actualIndices.push(actualIdx)
    }

    // If no valid indices, return empty
    if (actualIndices.length === 0) {
      return []
    }

    // Group by actual chunk to minimize API calls
    const actualChunkMap = new Map()
    for (let i = 0; i < actualIndices.length; i++) {
      const actualIdx = actualIndices[i]
      const actualChunk = Math.floor(actualIdx / chunkSize)
      if (!actualChunkMap.has(actualChunk)) {
        actualChunkMap.set(actualChunk, [])
      }
      actualChunkMap.get(actualChunk).push({ displayLocalIdx: i, actualIdx })
    }

    // Fetch needed chunks and assemble results in display order
    const results = new Array(actualIndices.length)
    for (const [actualChunkNum, indices] of actualChunkMap) {
      const items = await basePageProviderForStrip.value(actualChunkNum, chunkSize)
      for (const { displayLocalIdx, actualIdx } of indices) {
        const localIdx = actualIdx - (actualChunkNum * chunkSize)
        results[displayLocalIdx] = items[localIdx]
      }
    }

    return results
  }
})

// Item getter for strip - reads directly from mediaList or itemsCache, skipping locally removed items
const stripItemGetter = computed(() => {
  // Access localRemovedIds.value to make this reactive
  const removedIds = localRemovedIds.value

  if (props.mediaList) {
    return (displayIndex) => {
      // Translate display index to actual index, skipping removed items
      let actualIndex = 0
      let validCount = 0
      const targetIndex = getActualIndex(displayIndex)

      // If no removed items, direct lookup
      if (removedIds.size === 0) {
        return props.mediaList.getItem(targetIndex)
      }

      // Find the targetIndex-th non-removed item
      while (validCount <= targetIndex) {
        const item = props.mediaList.getItem(actualIndex)
        if (!item) return null // Past loaded items

        if (!removedIds.has(itemIdentity(item))) {
          if (validCount === targetIndex) {
            return item
          }
          validCount++
        }
        actualIndex++
      }
      return null
    }
  }

  // pageProvider path - use itemsCache and skip removed items
  return (displayIndex) => {
    const targetIndex = getActualIndex(displayIndex)

    // If no removed items, direct lookup
    if (removedIds.size === 0) {
      return itemsCache.value.get(targetIndex) || null
    }

    // Find the targetIndex-th non-removed item in the cache
    let actualIndex = 0
    let validCount = 0
    const maxCacheIndex = Math.max(...itemsCache.value.keys(), -1)

    while (actualIndex <= maxCacheIndex + removedIds.size) {
      const item = itemsCache.value.get(actualIndex)
      if (item && !removedIds.has(itemIdentity(item))) {
        if (validCount === targetIndex) {
          return item
        }
        validCount++
      }
      actualIndex++
    }
    return null
  }
})

// Load items on demand
async function ensureItemLoaded(index) {
  // Guard against NaN or invalid indices
  if (!Number.isFinite(index) || index < 0) {
    console.warn(`Invalid index for ensureItemLoaded: ${index}`)
    return
  }

  // If using shared mediaList, delegate to it
  if (props.mediaList) {
    // Check if already in shared cache
    if (props.mediaList.getItem(index)) {
      return
    }
    // Load via shared mediaList (uses smaller page size for slideshow)
    await props.mediaList.ensureItemLoaded(index)
    return
  }

  // Local loading logic (when no shared mediaList)
  const pageSize = 50
  const pageNumber = Math.floor(index / pageSize)

  // Live chats can shift liveItemIds while a page is in flight (new media
  // completing or older chat media paging in). Bounded transient-error retries
  // live inside the shared page promise so concurrent callers awaiting the
  // same page all receive the retried result instead of rejecting early.
  let revisionHops = 0
  while (revisionHops < 8) {
    if (!slideshowViewActive) return
    // If item is already cached, return immediately
    if (itemsCache.value.has(index)) {
      return
    }

    // If page is already being loaded, wait for it. Retry only if it was
    // invalidated by a live list shift ('stale'), never on a clean short page.
    const existingLoad = loadingPages.value.get(pageNumber)
    if (existingLoad) {
      const outcome = await existingLoad
      if (itemsCache.value.has(index)) return
      if (outcome !== 'stale') return
      revisionHops++
      continue
    }

    const requestRevision = pageProviderCacheRevision

    // Start loading the page with bounded transient-error retries inside the
    // shared promise.
    const loadPromise = (async () => {
      try {
        let items = null
        let lastError = null
        for (let attempt = 0; attempt < 3; attempt++) {
          if (!slideshowViewActive) return 'cancelled'
          if (requestRevision !== pageProviderCacheRevision) return 'stale'
          try {
            items = await props.pageProvider(pageNumber, pageSize)
            lastError = null
            break
          } catch (error) {
            lastError = error
            if (!slideshowViewActive) return 'cancelled'
            if (requestRevision !== pageProviderCacheRevision) return 'stale'
            if (attempt < 2) {
              await new Promise(resolve => setTimeout(resolve, 150 * (attempt + 1)))
            }
          }
        }
        if (!slideshowViewActive) return 'cancelled'
        if (lastError) {
          console.error(`Failed to load page ${pageNumber}:`, lastError)
          throw lastError
        }

        if (requestRevision !== pageProviderCacheRevision) {
          console.debug(`Slideshow: Ignoring stale page ${pageNumber} load after live list shift`)
          return 'stale'
        }

        const startIndex = pageNumber * pageSize
        items.forEach((item, i) => {
          itemsCache.value.set(startIndex + i, item)
        })

        // Detect stale totalCount - if we got fewer items than expected on a page,
        // the actual total is smaller than localTotalCount
        const expectedItemsOnPage = Math.min(pageSize, localTotalCount.value - startIndex)
        if (items.length < expectedItemsOnPage && items.length < pageSize) {
          const actualTotal = startIndex + items.length
          if (actualTotal < localTotalCount.value) {
            console.warn(`Slideshow: Adjusting totalCount from ${localTotalCount.value} to ${actualTotal} (page ${pageNumber} had ${items.length} items, expected ${expectedItemsOnPage})`)
            localTotalCount.value = actualTotal

            // If currentIndex is now out of bounds, clamp it
            if (currentIndex.value >= actualTotal && actualTotal > 0) {
              console.warn(`Slideshow: Clamping currentIndex from ${currentIndex.value} to ${actualTotal - 1}`)
              currentIndex.value = actualTotal - 1
            }
          }
        }
        return 'ok'
      } finally {
        if (loadingPages.value.get(pageNumber) === loadPromise) {
          loadingPages.value.delete(pageNumber)
        }
      }
    })()

    loadingPages.value.set(pageNumber, loadPromise)
    const outcome = await loadPromise
    if (itemsCache.value.has(index)) return
    if (outcome === 'stale') {
      revisionHops++
      continue
    }
    // Page resolved cleanly without this index (e.g. out of range) — stop.
    return
  }
}

// Preload nearby items for smooth navigation
async function preloadNearbyItems(displayIndex) {
  const range = 5 // Preload 5 items before and after
  for (let i = Math.max(0, displayIndex - range); i <= Math.min(localTotalCount.value - 1, displayIndex + range); i++) {
    const actualIndex = getActualIndex(i)
    ensureItemLoaded(actualIndex)
  }
}

function itemAtDisplayIndex(displayIndex) {
  if (props.items) return withAssetHeadOverride(props.items[displayIndex] || null)
  return withAssetHeadOverride(stripItemGetter.value(displayIndex))
}

// Warm actual media bytes after the current hero has painted. Metadata/page
// preloading alone is not enough over Wi-Fi: without this, changing the index
// creates the next media element before Chromium has fetched its source.
async function preloadNearbyMedia(displayIndex) {
  cancelMediaPreloads()
  const epoch = mediaPreloadEpoch
  const abort = new AbortController()
  mediaPreloadAbort = abort
  await heroSharpSettled()
  if (epoch !== mediaPreloadEpoch || !slideshowViewActive || abort.signal.aborted) return
  const indices = nearbyPreloadIndices(
    isViewingSet.value ? setViewIndex.value : displayIndex,
    isViewingSet.value ? currentSetView.value.items.length : localTotalCount.value,
    preloadDirection,
    MEDIA_PRELOAD_LIMIT,
  )

  // Dwell promise shared by neighbor video warmups so video thumbnails and
  // bytes start independently of image decodes while still skipping rapid paging.
  const videoDwell = new Promise((resolve) => {
    mediaPreloadVideoTimer = setTimeout(() => {
      mediaPreloadVideoTimer = null
      resolve()
    }, 220)
    abort.signal.addEventListener('abort', () => resolve(), { once: true })
  })

  await Promise.all(indices.map(async (nearbyIndex, order) => {
    if (epoch !== mediaPreloadEpoch || !slideshowViewActive || abort.signal.aborted) return
    const actualIndex = getActualIndex(nearbyIndex)
    if (!props.items && !isViewingSet.value) await ensureItemLoaded(actualIndex).catch(() => {})
    if (epoch !== mediaPreloadEpoch || !slideshowViewActive || abort.signal.aborted) return

    const item = isViewingSet.value ? currentSetView.value.items[nearbyIndex] : itemAtDisplayIndex(nearbyIndex)
    if (!item?.file_hash || isAudioType(item) || isStructuredType(item)) return
    if (isVideoType(item)) {
      if (order >= VIDEO_PRELOAD_LIMIT) return
      await videoDwell
      if (epoch !== mediaPreloadEpoch || !slideshowViewActive || abort.signal.aborted) return
      await preloadAndDecodeImage(getThumbnailUrl(item.file_hash, 1024, { mode: 'fit' }), { signal: abort.signal })
      if (epoch !== mediaPreloadEpoch || !slideshowViewActive || abort.signal.aborted) return
      if (shouldPreloadVideoBytes(item.file_size)) {
        await preloadSmallVideo(item.file_hash, abort.signal)
      }
      return
    }
    const heavy = tierServesOriginal(item, 'screen')
    if (heavy && order >= ORIGINAL_PRELOAD_LIMIT) return
    await preloadAndDecodeImage(getImageTierUrl(item, 'screen'), { heavy, signal: abort.signal })
  }))
}

// Navigation

// Index of the item the user is actually LOOKING at. currentIndex can briefly
// disagree with the on-screen item while arrival pins / drift correction are
// reconciling a mutating list (generate-forever), so relative navigation must
// step from the anchor's real position, not from a possibly-drifted index.
function displayAnchorIndex() {
  // A nav is already pending (target page still loading): chain from its
  // target so rapid keypresses each advance one step.
  if (isUserNavigating.value) return currentIndex.value
  if (props.items || props.mediaList || isRandomized.value) return currentIndex.value
  if (currentMediaId.value == null || localRemovedIds.value.size > 0) return currentIndex.value
  const occurrenceKey = displayItem.value?._slideshowItemKey
  for (const [index, item] of itemsCache.value.entries()) {
    if (item && (occurrenceKey != null
      ? item._slideshowItemKey === occurrenceKey
      : itemIdentity(item) === currentMediaId.value)) return index
  }
  return currentIndex.value
}

// Step `delta` items from the on-screen anchor. Landing on index 0 (the newest)
// is the ONLY way follow mode turns on; landing anywhere else always leaves it.
// Returns false when the target is out of range (caller decides wrap/stop).
function stepFromAnchor(delta) {
  const target = displayAnchorIndex() + delta
  if (target < 0 || target >= localTotalCount.value) return false
  preloadDirection = delta < 0 ? -1 : 1
  clearLiveAdvanceQueue()
  followStream.value = target === 0
  if (target === currentIndex.value) {
    // The index had drifted off the anchor and already points at the target.
    // Assigning the same value is reactively inert (no watcher would fire), so
    // accept the cached item directly and apply the user-nav side effects here.
    const item = baseCurrentItem.value
    if (item?.id) {
      const identity = itemIdentity(item)
      currentMediaId.value = identity
      emit('update:currentMediaId', identity)
      applyDisplayItem(item)
      if (gridMultiSelectMode.value) {
        gridMultiSelectMode.value = false
        gridSelectedCells.value = []
      }
      setOverviewData.value = null
      gridOverviewData.value = null
    } else {
      // Target not loaded yet: leave the index in place, kick the page load
      // (the currentIndex watcher won't fire for an unchanged index), and let
      // the accept path land it once the item arrives.
      isUserNavigating.value = true
      void ensureItemLoaded(getActualIndex(target))
    }
    return true
  }
  isUserNavigating.value = true
  currentIndex.value = target
  return true
}

function next() {
  // Handle set view navigation
  if (isViewingSet.value) {
    if (setViewIndex.value < currentSetView.value.items.length - 1) {
      setViewIndex.value++
    } else if (loopEnabled.value) {
      setViewIndex.value = 0
    }
    return
  }

  if (stepFromAnchor(1)) {
    resetSlideshowTimer()
  } else if (loopEnabled.value) {
    clearLiveAdvanceQueue()
    isUserNavigating.value = true
    currentIndex.value = 0
    followStream.value = true
    resetSlideshowTimer()
  } else {
    stopSlideshow()
  }
}

function previous() {
  // Handle set view navigation
  if (isViewingSet.value) {
    if (setViewIndex.value > 0) {
      setViewIndex.value--
    }
    return
  }

  if (stepFromAnchor(-1)) {
    resetSlideshowTimer()
  }
}

function goToFirst() {
  preloadDirection = -1
  clearLiveAdvanceQueue()
  isUserNavigating.value = true
  currentIndex.value = 0
  followStream.value = true
  resetSlideshowTimer()
}

function goToLast() {
  preloadDirection = 1
  clearLiveAdvanceQueue()
  isUserNavigating.value = true
  currentIndex.value = localTotalCount.value - 1
  followStream.value = currentIndex.value === 0
  resetSlideshowTimer()
}

function goToIndex(index) {
  if (index >= 0 && index < localTotalCount.value) {
    preloadDirection = index < displayAnchorIndex() ? -1 : 1
    clearLiveAdvanceQueue()
    isUserNavigating.value = true
    currentIndex.value = index
    followStream.value = currentIndex.value === 0
    resetSlideshowTimer()
  }
}

// Set view navigation - pushes a new slideshow context for set items
async function enterSetView(mediaId, startIndex = 0) {
  console.log('[enterSetView] Called with mediaId:', mediaId, 'startIndex:', startIndex, 'setViewLoading:', setViewLoading.value)

  // Guard against undefined/null mediaId
  if (!mediaId) {
    console.error('[enterSetView] Called with undefined/null mediaId')
    return
  }

  // Guard against duplicate calls while loading
  if (setViewLoading.value) {
    console.warn('[enterSetView] Already loading, ignoring duplicate call')
    return
  }

  setViewLoading.value = true

  // Timeout protection: reset stuck loading state after 10 seconds
  const timeout = setTimeout(() => {
    if (setViewLoading.value) {
      console.error('[enterSetView] Timed out, resetting loading state')
      setViewLoading.value = false
    }
  }, 10000)

  try {
    const response = await axios.get(`/api/media/${mediaId}/content`)
    const data = response.data
    console.log('[enterSetView] Got response:', { items: data.items?.length, title: data.title })

    // Filter to only resolved items (items that exist in the library)
    const resolvedItems = setMembersFromContent(data)

    console.log('[enterSetView] Resolved items:', resolvedItems.length)
    if (resolvedItems.length === 0) {
      console.warn('Set has no resolved items')
      return
    }

    // Push new set view context onto stack
    setViewStack.value.push({
      items: resolvedItems,
      title: data.title || '',
      returnToIndex: currentIndex.value,
      setMediaId: mediaId,  // Store the set's media ID for title editing
      // The set's own Asset, for removing members. A bare set payload has none.
      setAssetId: displayItem.value && hasAssetIdentity(displayItem.value) && itemPayloadId(displayItem.value) === mediaId
        ? itemIdentity(displayItem.value)
        : null,
    })
    setViewIndex.value = startIndex // Start at specified item
    setOverviewData.value = null // Clear overview data since we're now inside the set
    console.log('[enterSetView] Pushed to setViewStack, length now:', setViewStack.value.length, 'startIndex:', startIndex)
  } catch (e) {
    console.error('Failed to load set content:', e)
  } finally {
    clearTimeout(timeout)
    setViewLoading.value = false
  }
}

function exitSetView() {
  if (setViewStack.value.length > 0) {
    setViewStack.value.pop()
    setViewIndex.value = 0 // Reset index
    // Re-arm the advance engine now that the sub-view is closed.
    scheduleAdvance()
  }
}

// Handle item selection from SetOverview component
function handleSetItemSelect(event) {
  const { index, item, setData } = event
  console.log('[handleSetItemSelect] index:', index, 'item:', item.resolved?.id)

  // Enter the set view at the clicked item's index
  // We need to use displayItem.id to get the set's mediaId
  if (displayItem.value) {
    enterSetView(itemPayloadId(displayItem.value), index)
  }
}

// Handle SetOverview loaded event to get title for the pill display
function handleSetOverviewLoaded(data) {
  setOverviewData.value = data
}

// Set title editing functions
async function startEditingSetTitle() {
  if (!currentSetView.value || isEditingSetTitle.value) return
  // Capture current width before switching to input
  if (setTitleContainer.value) {
    setTitleContainerWidth.value = setTitleContainer.value.offsetWidth
  }
  isEditingSetTitle.value = true
  editingSetTitle.value = currentSetView.value.title || ''
  await nextTick()
  setTitleInput.value?.focus()
  setTitleInput.value?.select()
}

async function saveSetTitle() {
  if (!isEditingSetTitle.value) return

  const newTitle = editingSetTitle.value.trim()

  // Get the media ID of the set from the view stack
  const setMediaId = currentSetView.value?.setMediaId

  if (setMediaId && currentSetView.value) {
    try {
      await axios.patch(`/api/media/${setMediaId}/content`, {
        title: newTitle || null
      })
      // Update the local title
      currentSetView.value.title = newTitle || ''
    } catch (e) {
      console.error('Failed to update set title:', e)
    }
  }

  isEditingSetTitle.value = false
  editingSetTitle.value = ''
  setTitleContainerWidth.value = null  // Reset width lock
}

function cancelSetTitleEdit() {
  isEditingSetTitle.value = false
  editingSetTitle.value = ''
  setTitleContainerWidth.value = null  // Reset width lock
}

// Set overview title editing functions (when viewing set overview, before entering)
async function startEditingSetOverviewTitle() {
  if (!displayItem.value || isEditingSetOverviewTitle.value) return
  // Capture current width before switching to input
  if (setOverviewTitleContainer.value) {
    setOverviewTitleContainerWidth.value = setOverviewTitleContainer.value.offsetWidth
  }
  isEditingSetOverviewTitle.value = true
  editingSetOverviewTitle.value = setOverviewData.value?.title || ''
  await nextTick()
  setOverviewTitleInput.value?.focus()
  setOverviewTitleInput.value?.select()
}

async function saveSetOverviewTitle() {
  if (!isEditingSetOverviewTitle.value) return

  const newTitle = editingSetOverviewTitle.value.trim()
  const setMediaId = itemPayloadId(displayItem.value)

  if (setMediaId) {
    try {
      await axios.patch(`/api/media/${setMediaId}/content`, {
        title: newTitle || null
      })
      // Update the local overview data
      if (setOverviewData.value) {
        setOverviewData.value.title = newTitle || ''
      } else {
        setOverviewData.value = { title: newTitle || '' }
      }
    } catch (e) {
      console.error('Failed to update set title:', e)
    }
  }

  isEditingSetOverviewTitle.value = false
  editingSetOverviewTitle.value = ''
  setOverviewTitleContainerWidth.value = null
}

function cancelSetOverviewTitleEdit() {
  isEditingSetOverviewTitle.value = false
  editingSetOverviewTitle.value = ''
  setOverviewTitleContainerWidth.value = null
}

// Grid overview title editing functions (when viewing grid overview, before entering)
async function startEditingGridOverviewTitle() {
  if (!displayItem.value || isEditingGridOverviewTitle.value) return
  // Capture current width before switching to input
  if (gridOverviewTitleContainer.value) {
    gridOverviewTitleContainerWidth.value = gridOverviewTitleContainer.value.offsetWidth
  }
  isEditingGridOverviewTitle.value = true
  editingGridOverviewTitle.value = gridOverviewData.value?.title || ''
  await nextTick()
  gridOverviewTitleInput.value?.focus()
  gridOverviewTitleInput.value?.select()
}

async function saveGridOverviewTitle() {
  if (!isEditingGridOverviewTitle.value) return

  const newTitle = editingGridOverviewTitle.value.trim()
  const gridMediaId = itemPayloadId(displayItem.value)

  if (gridMediaId) {
    try {
      await axios.patch(`/api/media/${gridMediaId}/content`, {
        title: newTitle || null
      })
      // Update the local overview data
      if (gridOverviewData.value) {
        gridOverviewData.value.title = newTitle || ''
      } else {
        gridOverviewData.value = { title: newTitle || '' }
      }
    } catch (e) {
      console.error('Failed to update grid title:', e)
    }
  }

  isEditingGridOverviewTitle.value = false
  editingGridOverviewTitle.value = ''
  gridOverviewTitleContainerWidth.value = null
}

function cancelGridOverviewTitleEdit() {
  isEditingGridOverviewTitle.value = false
  editingGridOverviewTitle.value = ''
  gridOverviewTitleContainerWidth.value = null
}

// Grid item view title editing functions (when viewing expanded cell)
async function startEditingGridTitle() {
  if (!currentGridView.value || isEditingGridTitle.value) return
  // Capture current width before switching to input
  if (gridTitleContainer.value) {
    gridTitleContainerWidth.value = gridTitleContainer.value.offsetWidth
  }
  isEditingGridTitle.value = true
  editingGridTitle.value = currentGridView.value.title || ''
  await nextTick()
  gridTitleInput.value?.focus()
  gridTitleInput.value?.select()
}

async function saveGridTitle() {
  if (!isEditingGridTitle.value) return

  const newTitle = editingGridTitle.value.trim()
  const gridMediaId = currentGridView.value?.gridMediaId

  if (gridMediaId && currentGridView.value) {
    try {
      await axios.patch(`/api/media/${gridMediaId}/content`, {
        title: newTitle || null
      })
      // Update the local title
      currentGridView.value.title = newTitle || ''
    } catch (e) {
      console.error('Failed to update grid title:', e)
    }
  }

  isEditingGridTitle.value = false
  editingGridTitle.value = ''
  gridTitleContainerWidth.value = null
}

function cancelGridTitleEdit() {
  isEditingGridTitle.value = false
  editingGridTitle.value = ''
  gridTitleContainerWidth.value = null
}

// Current set view context (top of stack)
const currentSetView = computed(() => {
  if (setViewStack.value.length === 0) return null
  return setViewStack.value[setViewStack.value.length - 1]
})

// Grid view navigation - pushes context for viewing expanded cell with full slideshow features
function enterGridView(gridData, row, col, gridMediaId) {
  gridViewStack.value.push({
    rows: gridData.rows,
    cols: gridData.cols,
    title: gridData.title,
    cells: gridData.cells,
    cellMap: gridData.cellMap,
    rowHeaders: gridData.rowHeaders,
    colHeaders: gridData.colHeaders,
    layout: gridData.layout,
    // Where each showing row and column sits in the whole grid.
    shownRows: gridData.shownRows,
    shownCols: gridData.shownCols,
    gridMediaId: gridMediaId,  // Store the grid's media ID for title editing
    gridAssetId: displayItem.value && hasAssetIdentity(displayItem.value) && itemPayloadId(displayItem.value) === gridMediaId
      ? itemIdentity(displayItem.value)
      : null,
  })
  gridViewRow.value = row
  gridViewCol.value = col
  gridOverviewData.value = null  // Clear overview data since we're now inside the grid
  resetZoom() // Reset zoom when entering grid cell view
  stopSlideshow() // Pause slideshow when entering grid view
}

function exitGridView() {
  if (gridViewStack.value.length > 0) {
    gridViewStack.value.pop()
    gridViewRow.value = 0
    gridViewCol.value = 0
    gridHeadersExpanded.value = false
    resetZoom()
    // Re-arm the advance engine now that the sub-view is closed.
    scheduleAdvance()
  }
}

// Current grid view context (top of stack)
const currentGridView = computed(() => {
  if (gridViewStack.value.length === 0) return null
  return gridViewStack.value[gridViewStack.value.length - 1]
})

// Current row/column header text for grid view position indicator
const currentRowHeader = computed(() => {
  return currentGridView.value?.rowHeaders?.[gridViewRow.value] || null
})
const currentColHeader = computed(() => {
  return currentGridView.value?.colHeaders?.[gridViewCol.value] || null
})
const fullPositionText = computed(() => {
  const row = currentRowHeader.value || `Row ${gridViewRow.value + 1}`
  const col = currentColHeader.value || `Col ${gridViewCol.value + 1}`
  return `${row} × ${col}`
})

// Linear position in reading order (row-major)
const gridLinearPosition = computed(() => {
  if (!currentGridView.value) return 1
  return (gridViewRow.value * currentGridView.value.cols) + gridViewCol.value + 1
})
const gridTotalCells = computed(() => {
  if (!currentGridView.value) return 1
  return currentGridView.value.rows * currentGridView.value.cols
})

// Mini-map configuration for grid position visualization
const miniMapGrid = ref(null)
const miniMapConfig = computed(() => {
  if (!currentGridView.value) return null
  const { rows, cols } = currentGridView.value
  const maxDimension = Math.max(rows, cols)

  // Calculate cell size based on grid dimension
  let cellSize
  if (maxDimension <= 20) cellSize = 10
  else if (maxDimension <= 50) cellSize = Math.max(4, Math.floor(200 / maxDimension))
  else cellSize = Math.max(2, Math.floor(200 / maxDimension))

  return {
    rows,
    cols,
    cellSize,
    width: cols * cellSize,
    height: rows * cellSize
  }
})

// Handle click on mini-map to navigate to cell
function handleMiniMapClick(event) {
  if (!miniMapGrid.value || !miniMapConfig.value) return

  const rect = miniMapGrid.value.getBoundingClientRect()
  const x = event.clientX - rect.left
  const y = event.clientY - rect.top

  const { cellSize, rows, cols } = miniMapConfig.value
  const gap = cellSize >= 6 ? 1 : 0
  const cellWithGap = cellSize + gap

  const col = Math.min(Math.max(0, Math.floor(x / cellWithGap)), cols - 1)
  const row = Math.min(Math.max(0, Math.floor(y / cellWithGap)), rows - 1)

  // Only navigate if cell has content
  if (getGridCellContent(row, col)?.resolved) {
    gridViewRow.value = row
    gridViewCol.value = col
  }
}

// Get cell content from current grid view
function getGridCellContent(row, col) {
  if (!currentGridView.value) return null
  const key = `${row}-${col}`
  return currentGridView.value.cellMap.get(key) || null
}

// Handle cell selection from GridViewer
function handleGridCellSelect({ row, col, cell, gridData }) {
  // Pass the current displayItem.id as the gridMediaId
  enterGridView(gridData, row, col, itemPayloadId(displayItem.value))
}

// Handle GridViewer loaded event to get title for the pill display
function handleGridOverviewLoaded(data) {
  gridOverviewData.value = data
}

// Handle selection change from GridViewer (multi-select mode)
function handleGridSelectionChange(selectedList) {
  gridSelectedCells.value = selectedList
}

// Toggle grid multi-select mode
function toggleGridMultiSelectMode() {
  gridMultiSelectMode.value = !gridMultiSelectMode.value
  if (!gridMultiSelectMode.value) {
    // Clear selections when exiting multi-select mode
    gridSelectedCells.value = []
    gridViewerRef.value?.clearSelection()
  }
}

// Clear grid selection
function clearGridSelection() {
  gridSelectedCells.value = []
  gridViewerRef.value?.clearSelection()
}

// Compare selected grid cells
function compareGridCells() {
  if (gridSelectedCells.value.length !== 2) return

  const [left, right] = gridSelectedCells.value
  emit('compare-with-source', {
    leftMediaId: left.mediaId,
    rightMediaId: right.mediaId
  })

  // Exit multi-select mode after starting compare
  gridMultiSelectMode.value = false
  gridSelectedCells.value = []
  gridViewerRef.value?.clearSelection()
}


// Effective total count - set items when viewing set, otherwise main count
const effectiveTotalCount = computed(() => {
  if (isViewingSet.value) {
    return currentSetView.value.items.length
  }
  return localTotalCount.value
})

// Effective current index - set index when viewing set, otherwise main index
const effectiveIndex = computed(() => {
  if (isViewingSet.value) {
    return setViewIndex.value
  }
  return currentIndex.value
})

// MediaImage owns thumbnail retries. A failed thumbnail must never evict the
// media record used by the viewer's info panel and marker controls.

// Slideshow controls
// Telemetry: slideshow_control_used — closed enum pinned to the actual
// controls: next | prev | play | pause | shuffle | loop | mute | unmute |
// timer_set | focus_mode.
const { track: trackTelemetry } = useTelemetry()
function trackControl(control) {
  trackTelemetry('slideshow_control_used', { control }, 'feature')
}

function toggleSlideshow() {
  if (preventClick.value) return
  allowMobilePlayback()
  isPlaying.value = !isPlaying.value
  trackControl(isPlaying.value ? 'play' : 'pause')
  scheduleAdvance()
}

function userNext() {
  trackControl('next')
  next()
}

function userPrevious() {
  trackControl('prev')
  previous()
}

// Retained names — both Play and follow-catch-up now flow through the single
// advance engine (scheduleAdvance), which paces per item (image dwell floor vs
// video natural-end) instead of a fixed interval. stopSlideshowTimer clears all
// arming; resetSlideshowTimer re-arms for the current item.
function stopSlideshowTimer() {
  if (dwellTimer) {
    clearTimeout(dwellTimer)
    dwellTimer = null
  }
  videoAdvanceArmed.value = false
  // Legacy interval handle (no longer used, cleared defensively).
  if (slideshowTimer.value) {
    clearInterval(slideshowTimer.value)
    slideshowTimer.value = null
  }
}

function resetSlideshowTimer() {
  scheduleAdvance()
}

function stopSlideshow() {
  // Turn off the manual Play timer, then re-evaluate: follow-catch-up may still
  // be active and should keep running (it is independent of Play).
  isPlaying.value = false
  scheduleAdvance()
}

function increaseDuration() {
  if (currentDurationIndex.value < DURATIONS.length - 1) {
    currentDurationIndex.value++
    resetSlideshowTimer()
  }
}

function decreaseDuration() {
  if (currentDurationIndex.value > 0) {
    currentDurationIndex.value--
    resetSlideshowTimer()
  }
}

// Click the interval pill to step through the preset durations (wraps around).
// Keyboard w/s still nudges up/down without wrapping.
function cycleDuration() {
  trackControl('timer_set')
  currentDurationIndex.value = (currentDurationIndex.value + 1) % DURATIONS.length
  resetSlideshowTimer()
}

// Toggle randomization
async function toggleRandomize() {
  if (preventClick.value) return
  trackControl('shuffle')
  const savedIndex = currentIndex.value
  clearLiveAdvanceQueue()

  if (isRandomized.value) {
    // Turn off randomization - keep same display index
    isRandomized.value = false
    shuffledIndices.value = []
    emit('update:randomized', false)
    emit('update:randomSeed', null)
  } else {
    // Turn on randomization with new seed - keep same display index
    const seed = Date.now()
    isRandomized.value = true
    shuffledIndices.value = createShuffledIndices(localTotalCount.value, seed)
    emit('update:randomized', true)
    emit('update:randomSeed', seed)
  }

  // Load the item at the new actual index
  const actualIndex = getActualIndex(savedIndex)
  await ensureItemLoaded(actualIndex)

  // Also preload the temp index item to avoid errors when we toggle
  const tempIndex = savedIndex === 0 ? Math.min(1, localTotalCount.value - 1) : 0
  const tempActualIndex = getActualIndex(tempIndex)
  await ensureItemLoaded(tempActualIndex)

  // Force reactivity by briefly changing index to trigger computed re-evaluation
  currentIndex.value = tempIndex
  await nextTick()
  currentIndex.value = savedIndex

  // Preload nearby items in background
  preloadNearbyItems(savedIndex)

  resetSlideshowTimer()
}

// Toggles
function toggleInfo() {
  showInfo.value = !showInfo.value
}

function toggleLoop() {
  if (preventClick.value) return
  loopEnabled.value = !loopEnabled.value
  trackControl('loop')
}

function toggleMute() {
  if (preventClick.value) return
  trackControl(isMuted.value ? 'unmute' : 'mute')
  if (isVideo.value) {
    toggleVideoMute()
    // Apply to the element immediately (the isMuted watcher also does this, but
    // setting it here keeps the DOM in lockstep with the toggle within the gesture).
    if (videoElement.value) {
      videoElement.value.muted = isMuted.value
      if (!isMuted.value) videoElement.value.volume = volume.value
    }
  }
}

let volumeHoverTimer = null
// The control bar is user-draggable, so the popup flips downward when there
// isn't room above the speaker button (~150px popup + margin).
const volumePopupOpensDown = ref(false)
function onVolumeHoverEnter() {
  if (['ios', 'android'].includes(desktop.kind)) return
  if (!isVideo.value) return
  if (volumeHoverTimer) {
    clearTimeout(volumeHoverTimer)
    volumeHoverTimer = null
  }
  const buttonTop = volumeButtonRef.value?.getBoundingClientRect().top ?? Infinity
  volumePopupOpensDown.value = buttonTop < 170
  showVolumeSlider.value = true
}
function onVolumeHoverLeave() {
  // Small delay so moving the cursor across the gap into the popup doesn't close it.
  if (volumeHoverTimer) clearTimeout(volumeHoverTimer)
  volumeHoverTimer = setTimeout(() => {
    showVolumeSlider.value = false
    volumeHoverTimer = null
  }, 200)
}

function handleVolumeInput(event) {
  const val = parseFloat(event.target.value)
  volume.value = val
  isMuted.value = val === 0
  // Apply immediately (see toggleMute) so dragging the slider updates audio live.
  if (videoElement.value) {
    videoElement.value.muted = isMuted.value
    videoElement.value.volume = val
  }
}

useLightDismiss({
  isOpen: () => showVolumeSlider.value,
  inside: () => [volumeSliderRef.value, volumeButtonRef.value],
  close: () => { showVolumeSlider.value = false },
  // It opens on hover, so pressing elsewhere (Pause) must still act.
  consume: false,
})

// --- Video transport (filmstrip scrubber) ---

const videoTransport = useVideoTransport({
  video: videoElement,
  playback: () => msePlayback,
  source: () => (isVideo.value && displayItem.value?.file_path
    ? { filePath: displayItem.value.file_path, duration: displayItem.value.duration }
    : null),
  onControl: trackControl,
})
// A video built from clips: its controls, and its unsaved changes played live.
const production = useSlideshowProduction({
  item: () => (isVideo.value && !displayItem.value?._placeholder && !displayItem.value?.deleted_at && !props.isTrashView ? displayItem.value : null),
  ready: () => mediaLoaded.value,
  muted: isMuted,
  volume,
  autoplay: () => mobileAutoplayAllowed.value,
  transport: videoTransport,
})
const shownTransport = computed(() => (production.live.value ? production.transport : videoTransport))
const videoPaused = computed(() => shownTransport.value.paused.value)
// The live picture has no loop boundary to advance on: the dwell is counted again.
watch(production.live, () => scheduleAdvance())

// A save already on its way is waited for, not repeated.
let productionSave = null
function saveProduction() {
  const editor = production.editor.value
  if (!editor) return null
  if (productionSave?.editor !== editor) {
    const save = { editor, done: saveProductionVersion(editor).finally(() => { if (productionSave === save) productionSave = null }) }
    productionSave = save
  }
  return productionSave.done
}

async function saveProductionVersion(editor) {
  try {
    const saved = await editor.saveVersion('Edited by hand')
    if (!saved) return null
    addToast(`Saved version ${saved.revision_number}`, 'success')
    sourceViewStack.value = []
    handleAssetCurrentRevisionChanged({ asset_id: saved.asset_id, media_id: saved.media_id })
    return saved
  } catch (error) {
    addToast(error?.response?.data?.detail || "Couldn't save the version", 'error')
    return false
  }
}

function toggleVideoTransport() {
  showVideoTransport.value = !showVideoTransport.value
  trackControl(showVideoTransport.value ? 'video_transport_show' : 'video_transport_hide')
}

function toggleFocusMode() {
  if (preventClick.value) return
  focusMode.value = !focusMode.value
  trackControl('focus_mode')
}

// Idle cursor hiding (all modes, like a video player)
function showCursor() {
  document.body.classList.remove('slideshow-cursor-hidden')
}

function hideCursor() {
  document.body.classList.add('slideshow-cursor-hidden')
}

// Track the latest cursor position so the hide timeout can check what's
// actually under the pointer (the slideshow vs. a modal/popup on top).
let lastMouseX = null
let lastMouseY = null

// Only hide the cursor when the topmost element under the pointer belongs to
// the slideshow overlay. Modals/popups (settings, crash dialog, etc.) are
// teleported to <body> as siblings of the overlay, so when one is open the
// element under the cursor is the modal — and we keep the cursor visible.
function cursorOverSlideshow() {
  // No pointer position yet (opened by click or key without moving): the
  // slideshow fills the view, so treat the pointer as over it.
  if (!overlay.value || lastMouseX === null) return true
  const el = document.elementFromPoint(lastMouseX, lastMouseY)
  return !el || overlay.value.contains(el)
}

// A key press brings the chrome back but leaves the pointer hidden: only the
// mouse shows the pointer.
let keyWokeChrome = false
function resetCursorTimeout({ showPointer = true } = {}) {
  // Clear existing timeout
  if (cursorTimeout) {
    clearTimeout(cursorTimeout)
  }

  // Chrome a key brought back under a resting pointer isn't being hovered,
  // until the mouse moves.
  keyWokeChrome = !showPointer && (keyWokeChrome || chromeIdle.value)
  if (showPointer) showCursor()
  chromeIdle.value = false

  // Hide the idle cursor like a video player does.
  if (slideshowViewActive && !contextMenu.state.value.visible) {
    cursorTimeout = setTimeout(() => {
      // Don't hide if the pointer is over a modal/popup floating on top.
      if (cursorOverSlideshow()) {
        hideCursor()
        // Keep the chrome up while the mouse rests on it or drags the bar.
        if (chromeAutoHides.value && (keyWokeChrome || !mouseOverChrome()) && !isDragging.value) chromeIdle.value = true
      }
    }, CURSOR_HIDE_DELAY)
  }
}

// A finger lifted off a control is not hovering it; only a mouse holds the chrome up.
function mouseOverChrome() {
  if (lastMouseX === null || lastPointerWasTouch) return false
  const el = document.elementFromPoint(lastMouseX, lastMouseY)
  return !!el?.closest('.z-chrome:not([data-window-drag-region]), .z-menu')
}

// A tap or click reveals hidden chrome and restarts the idle countdown.
// Only a real mouse move clears the touch flag: Safari sends compat
// mousemoves after a tap.
let lastPointerWasTouch = false
function handleChromePointerDown(event) {
  lastPointerWasTouch = event.pointerType === 'touch'
  if (chromeAutoHides.value) resetCursorTimeout()
}
function handleChromePointerMove(event) {
  if (event.pointerType === 'mouse') lastPointerWasTouch = false
}

function handleMouseMove(event) {
  if (event) {
    lastMouseX = event.clientX
    lastMouseY = event.clientY
  }
  if (slideshowViewActive) {
    resetCursorTimeout()
  }
}

// Keys whose setting lives on the bar (play, interval, shuffle, loop, sound)
// or that show the scrubber bring the quiet chrome back briefly. Stepping,
// zoom and the like stay on the picture.
const CHROME_WAKE_KEYS = new Set([' ', 'ArrowUp', 'w', 'ArrowDown', 's', 'r', 'l', 'm', 'v'])
function wakeChromeForKey(key) {
  if (chromeAutoHides.value && CHROME_WAKE_KEYS.has(key)) resetCursorTimeout({ showPointer: false })
}

function cleanupCursorTimeout() {
  if (cursorTimeout) {
    clearTimeout(cursorTimeout)
    cursorTimeout = null
  }
  showCursor()
  chromeIdle.value = false
}

function toggleOrientation() {
  if (preventClick.value) return
  controlBarOrientationPref.value = controlBarOrientationPref.value === 'horizontal' ? 'vertical' : 'horizontal'
  const settings = loadSettings()
  settings.controlBarOrientation = controlBarOrientationPref.value
  saveSettings(settings)
}

// Control bar dragging
function startDrag(event) {
  if (barDocked.value) {
    // A docked band only lifts off after a real drag, so its buttons still click.
    pendingUndock = true
    isDragging.value = true
    dragDistance.value = 0
    preventClick.value = false
    dragStart.value = { x: 0, y: 0, initialX: event.clientX, initialY: event.clientY }
    document.addEventListener('mousemove', onDrag)
    document.addEventListener('mouseup', stopDrag)
    return
  }
  isDragging.value = true
  dragDistance.value = 0
  preventClick.value = false
  const rect = controlBar.value.getBoundingClientRect()

  // If no edge anchors are set yet, initialize them based on current visual position
  // This prevents the "hop" when transitioning from centered to edge-anchored positioning
  if (controlBarEdgeAnchors.value.horizontal === null || controlBarEdgeAnchors.value.vertical === null) {
    const sidebarWidth = ((showSidebar.value && !focusMode.value) ? SIDEBAR_WIDTH : 0)
    const containerRect = overlay.value.getBoundingClientRect()
    const containerWidth = containerRect.width
    const containerHeight = containerRect.height
    const controlBarWidth = controlBar.value.offsetWidth
    const controlBarHeight = controlBar.value.offsetHeight

    // Calculate current position relative to container
    const currentX = rect.left - containerRect.left
    const currentY = rect.top - containerRect.top

    // Calculate distances from edges (clamped non-negative in case the bar's
    // actual position is already behind the sidebar/strip from a stale state)
    const distanceFromLeft = Math.max(0, currentX)
    const distanceFromRight = Math.max(0, (containerWidth - sidebarWidth) - (currentX + controlBarWidth))
    const distanceFromTop = Math.max(0, currentY)
    // Account for image strip when calculating bottom distance (consistent with controlBarStyle)
    const relatedStripOffset = (showImageStrip.value && !focusMode.value) ? STRIP_HEIGHT : 0
    const distanceFromBottom = Math.max(0, containerHeight - relatedStripOffset - (currentY + controlBarHeight))

    // Set initial anchors
    controlBarEdgeAnchors.value = {
      horizontal: distanceFromLeft < distanceFromRight ? 'left' : 'right',
      vertical: distanceFromTop < distanceFromBottom ? 'top' : 'bottom',
      horizontalDistance: distanceFromLeft < distanceFromRight ? distanceFromLeft : distanceFromRight,
      verticalDistance: distanceFromTop < distanceFromBottom ? distanceFromTop : distanceFromBottom
    }
  }

  dragStart.value = {
    x: event.clientX - rect.left,
    y: event.clientY - rect.top,
    initialX: event.clientX,
    initialY: event.clientY
  }
  document.addEventListener('mousemove', onDrag)
  document.addEventListener('mouseup', stopDrag)
  event.preventDefault()
}

function onDrag(event) {
  if (isDragging.value && pendingUndock) {
    const ddx = event.clientX - dragStart.value.initialX
    const ddy = event.clientY - dragStart.value.initialY
    if (Math.hypot(ddx, ddy) < 10) return
    // Lift off: float the bar under the pointer and carry on dragging.
    pendingUndock = false
    preventClick.value = true
    const containerRect = overlay.value.getBoundingClientRect()
    dockEdge.value = null
    controlBarEdgeAnchors.value = {
      horizontal: 'left',
      vertical: 'top',
      horizontalDistance: Math.max(0, event.clientX - containerRect.left - 60),
      verticalDistance: Math.max(0, event.clientY - containerRect.top - 22)
    }
    dragStart.value = { x: 60, y: 22, initialX: dragStart.value.initialX, initialY: dragStart.value.initialY }
  }
  if (isDragging.value) {
    // Calculate drag distance
    const dx = event.clientX - dragStart.value.initialX
    const dy = event.clientY - dragStart.value.initialY
    dragDistance.value = Math.sqrt(dx * dx + dy * dy)

    // If dragged more than 5 pixels, prevent subsequent clicks and update position
    if (dragDistance.value > 5) {
      preventClick.value = true

      const containerRect = overlay.value.getBoundingClientRect()
      const x = event.clientX - containerRect.left - dragStart.value.x
      const y = event.clientY - containerRect.top - dragStart.value.y

      // In focus mode, treat sidebar/strip as if they're not there
      const sidebarWidth = ((showSidebar.value && !focusMode.value) ? SIDEBAR_WIDTH : 0)
      const relatedStripOffset = (showImageStrip.value && !focusMode.value) ? STRIP_HEIGHT : 0
      const containerWidth = containerRect.width
      const containerHeight = containerRect.height
      // Measure the pill, not the docked band it may be showing as mid-drag,
      // so leaving an edge zone puts it back under the pointer without a jump.
      // Right after a pull-off the DOM still shows the band until Vue re-renders.
      if (!barDocked.value && controlBar.value.dataset.dock === 'none') floatSize = { w: controlBar.value.offsetWidth, h: controlBar.value.offsetHeight }
      const controlBarWidth = floatSize.w
      const controlBarHeight = floatSize.h

      // Keep within container bounds, excluding the sidebar/strip so the bar
      // can never be dragged underneath them (which produced negative saved
      // distances that persisted after the sidebar closed — the bar would
      // then render off-screen).
      const maxX = containerWidth - sidebarWidth - controlBarWidth
      const maxY = containerHeight - relatedStripOffset - controlBarHeight

      const clampedX = Math.max(0, Math.min(x, maxX))
      const clampedY = Math.max(0, Math.min(y, maxY))

      // Determine horizontal edge (relative to viewing area, not full viewport)
      // Sidebar is on the right, so left distance is just clampedX
      const distanceFromLeft = clampedX
      // Right distance accounts for sidebar on right
      const distanceFromRight = (containerWidth - sidebarWidth) - (clampedX + controlBarWidth)

      // Determine vertical edge
      const distanceFromTop = clampedY
      // Account for image strip when calculating bottom distance (consistent with controlBarStyle)
      const distanceFromBottom = containerHeight - relatedStripOffset - (clampedY + controlBarHeight)

      // Update anchors based on nearest edges
      controlBarEdgeAnchors.value = {
        horizontal: distanceFromLeft < distanceFromRight ? 'left' : 'right',
        vertical: distanceFromTop < distanceFromBottom ? 'top' : 'bottom',
        horizontalDistance: distanceFromLeft < distanceFromRight ? distanceFromLeft : distanceFromRight,
        verticalDistance: distanceFromTop < distanceFromBottom ? distanceFromTop : distanceFromBottom
      }

      // Near an edge of the viewing area: show the bar docked there.
      dockPreview.value = dockZoneFor(
        event.clientX - containerRect.left,
        event.clientY - containerRect.top,
        containerWidth - sidebarWidth,
        containerHeight - relatedStripOffset
      )
    }
  }
}

function stopDrag() {
  if (isDragging.value) {
    isDragging.value = false
    document.removeEventListener('mousemove', onDrag)
    document.removeEventListener('mouseup', stopDrag)
    // A press on a docked band that never lifted off is just a click.
    if (pendingUndock) {
      pendingUndock = false
      return
    }
    if (dockPreview.value) {
      setDock(dockPreview.value)
      dockPreview.value = null
      setTimeout(() => {
        preventClick.value = false
      }, 100)
      return
    }

    // Floating: save edge anchors to localStorage
    const settings = loadSettings()
    settings.controlBarDock = 'none'
    settings.controlBarHorizontalEdge = controlBarEdgeAnchors.value.horizontal
    settings.controlBarVerticalEdge = controlBarEdgeAnchors.value.vertical
    settings.controlBarHorizontalDistance = controlBarEdgeAnchors.value.horizontalDistance
    settings.controlBarVerticalDistance = controlBarEdgeAnchors.value.verticalDistance
    // Clear old x/y settings
    delete settings.controlBarX
    delete settings.controlBarY
    dockEdge.value = null
    saveSettings(settings)

    // Reset preventClick after a brief delay (after click events fire)
    setTimeout(() => {
      preventClick.value = false
    }, 100)
  }
}

// Keyboard handling
function handleKeydown(event) {
  if (event.defaultPrevented || !slideshowViewActive) return
  // A dialog or menu above the slideshow owns its own dismissal.
  if (!isTopmostEscapeLayer(overlay.value)) return
  if (event.key === 'Escape') {
    consumeEscape(event)
    // Dismiss one viewer layer without touching the screen's navigation stack.
    if (isViewingGrid.value) exitGridView()
    else if (isViewingSet.value) exitSetView()
    else if (isViewingSource.value) goBackFromSource()
    else close()
    return
  }
  // Don't handle keyboard shortcuts if user is typing in an input/textarea
  const activeElement = document.activeElement
  if (isEditableElement(activeElement) || isEditableElement(event.target)) {
    return
  }

  // Delete and Backspace (with or without Cmd, the Mac convention) trash the
  // current item, as in the browser grid. Ctrl+Delete (Option+Delete on
  // macOS) skips Trash and deletes it permanently.
  if (event.key === 'Delete' || event.key === 'Backspace') {
    const permanent = isPermanentDeleteEvent(event) && currentItemCanSkipTrash()
    if (permanent || (!event.ctrlKey && !event.altKey)) {
      event.preventDefault()
      handleDeleteCurrentItem({ permanent })
      return
    }
  }

  // Chorded keys (Cmd+A, Cmd+F, Ctrl+…) belong to the browser and the app.
  if (event.metaKey || event.ctrlKey || event.altKey) return

  // Grid view mode: 4-directional navigation within grid
  if (isViewingGrid.value && currentGridView.value) {
    const grid = currentGridView.value
    const step = {
      ArrowRight: [0, 1], d: [0, 1], ArrowLeft: [0, -1], a: [0, -1],
      ArrowUp: [-1, 0], w: [-1, 0], ArrowDown: [1, 0], s: [1, 0],
    }[event.key]
    if (step) {
      event.preventDefault()
      // Skip empty cells: move to the nearest filled cell in that direction.
      let row = gridViewRow.value + step[0]
      let col = gridViewCol.value + step[1]
      while (row >= 0 && row < grid.rows && col >= 0 && col < grid.cols) {
        if (getGridCellContent(row, col)?.resolved) {
          gridViewRow.value = row
          gridViewCol.value = col
          resetZoom()
          break
        }
        row += step[0]
        col += step[1]
      }
      return
    }
    // Fall through to other key handlers (zoom, focus mode, etc.)
  }

  // The host's keys come first (a sheet's 1–5, Flow's ↑/W ↓/S).
  if (handleContextKey(event)) return

  wakeChromeForKey(event.key)
  switch (event.key) {
    case ' ':
      event.preventDefault()
      toggleSlideshow()
      break
    case 'ArrowRight':
    case 'd':
      event.preventDefault()
      userNext()
      break
    case 'ArrowLeft':
    case 'a':
      event.preventDefault()
      userPrevious()
      break
    case 'ArrowUp':
    case 'w':
      event.preventDefault()
      increaseDuration()
      break
    case 'ArrowDown':
    case 's':
      event.preventDefault()
      decreaseDuration()
      break
    case 'Home':
      event.preventDefault()
      goToFirst()
      break
    case 'End':
      event.preventDefault()
      goToLast()
      break
    case 'r':
      // Don't intercept Cmd+R or Ctrl+R (browser refresh)
      if (!event.metaKey && !event.ctrlKey) {
        event.preventDefault()
        toggleRandomize()
      }
      break
    case 'i':
      event.preventDefault()
      showSidebar.value = !showSidebar.value
      break
    case 'l':
      event.preventDefault()
      toggleLoop()
      break
    case 'm':
      event.preventDefault()
      toggleMute()
      break
    case 'h':
      event.preventDefault()
      showImageStrip.value = !showImageStrip.value
      break
    case '0':
      event.preventDefault()
      resetZoom()
      break
    case '=':
    case '+':
      event.preventDefault()
      zoomScale.value = Math.min(MAX_ZOOM, zoomScale.value * 1.25)
      clampPan()
      break
    case '-':
      event.preventDefault()
      zoomScale.value = Math.max(MIN_ZOOM, zoomScale.value / 1.25)
      clampPan()
      break
    case 'f':
      event.preventDefault()
      toggleFocusMode()
      break
    case 'v':
      // Toggle the video transport bar (only meaningful on videos, but the
      // preference itself is global so it sticks across items).
      if (!event.metaKey && !event.ctrlKey) {
        event.preventDefault()
        toggleVideoTransport()
      }
      break
    case ',':
    case '.':
      // Frame step (video-editor convention). Pauses the video.
      if (isVideo.value) {
        event.preventDefault()
        shownTransport.value.stepFrame(event.key === ',' ? -1 : 1)
      }
      break
    case 't':
      event.preventDefault()
      handleViewLineage()
      break
    case 'o':
      event.preventDefault()
      openInSystemViewer()
      break
    case 'S':
      // Shift+S reveals the current file in Finder (lowercase 's' is taken
      // by duration/down-navigation).
      if (event.shiftKey) {
        event.preventDefault()
        revealInFinder()
      }
      break
  }
}

function isEditableElement(element) {
  if (!element || element.nodeType !== 1) return false
  if (element.isContentEditable) return true
  if (element.tagName === 'TEXTAREA' || element.tagName === 'SELECT') return true
  return element.tagName === 'INPUT'
}

function close() {
  stopSlideshowTimer()
  emit('close')
}

// Header Back exits the mounted slideshow before navigating away from its screen.
useBackOverride(() => true, close)

// Dismiss the top viewer layer, then the slideshow itself.
function handleCloseClick() {
  if (isViewingGrid.value) {
    exitGridView()
    return
  }
  if (isViewingSet.value) {
    exitSetView()
    return
  }
  close()
}

async function openInSystemViewer() {
  if (!currentItem.value?.file_path) return

  if (isDesktop.value) {
    try {
      await openMediaFile(currentPayloadId.value, currentItem.value.file_path)
    } catch (e) {
      console.error('Failed to open in system viewer:', e)
      addToast('Could not open the file on this computer.', 'error')
    }
  }
}

// Reveal the current file in Finder (selects it in its enclosing folder).
// Bound to the control-strip document icon (click) and Shift+S.
async function revealInFinder() {
  if (!currentItem.value?.file_path) return

  if (isDesktop.value) {
    try {
      await revealMediaFile(currentPayloadId.value, currentItem.value.file_path)
    } catch (e) {
      console.error('Failed to reveal file:', e)
      addToast('Could not show the file on this computer.', 'error')
    }
  }
}

// Zoom and pan functions
const MIN_ZOOM = 1
const MAX_ZOOM = 10

function resetZoom() {
  zoomScale.value = 1
  panX.value = 0
  panY.value = 0
}

// Upgrade the hero past `screen` when the device pixels it needs at `scale`
// exceed it: the original when the server is on this machine, `full` when
// the bytes cross a network. Called as a zoom starts, not when it ends.
function ensureHeroTier(scale = zoomScale.value) {
  const item = heroImageItem.value
  if (!item || currentEditorFrame.value) return
  const { width, height } = containerSize.value
  const dpr = typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1
  const needed = neededDevicePx(item, width, height, { dpr, zoom: scale })
  const tier = pickImageTier(item, needed, { remote: isRemoteBackend() })
  if (tier === 'full' || tier === 'original') void requestHeroTier(tier)
}

watch(zoomScale, (scale, previous) => {
  if (scale > previous) ensureHeroTier(scale)
})

// At fit the hero may already need more than `screen` (a very large display).
// Locally, also decode the original once the slide settles so zoom is instant;
// remote links never prefetch full-resolution bytes.
let heroPrefetchTimer = null
watch(heroTier, (tier) => {
  clearTimeout(heroPrefetchTimer)
  if (tier !== 'screen') return
  ensureHeroTier()
  if (isRemoteBackend()) return
  const item = heroImageItem.value
  heroPrefetchTimer = setTimeout(() => {
    const idle = typeof window !== 'undefined' && window.requestIdleCallback
      ? (callback) => window.requestIdleCallback(callback, { timeout: 2000 })
      : (callback) => setTimeout(callback, 0)
    idle(() => {
      if (heroImageItem.value === item && heroTier.value === 'screen') prefetchHeroTier('original')
    })
  }, 800)
})
onUnmounted(() => clearTimeout(heroPrefetchTimer))

function clampPan() {
  // Clamp pan values to prevent image from going too far off-screen
  if (zoomScale.value <= 1) {
    panX.value = 0
    panY.value = 0
    return
  }

  const container = mediaContainerRef.value
  if (!container) return

  const rect = container.getBoundingClientRect()
  const maxPanX = (rect.width * (zoomScale.value - 1)) / 2
  const maxPanY = (rect.height * (zoomScale.value - 1)) / 2

  panX.value = Math.max(-maxPanX, Math.min(maxPanX, panX.value))
  panY.value = Math.max(-maxPanY, Math.min(maxPanY, panY.value))
}

function handleWheel(event) {
  // Only zoom if over the media container
  if (!mediaContainerRef.value?.contains(event.target)) return

  // Only zoom for images and videos, let other types (text, sets, grids) scroll naturally
  if (isAudio.value || isText.value || isSet.value || isGrid.value || isLayout.value || isSprite.value || isSheet.value || isPackage.value || isElement.value) return

  event.preventDefault()

  const delta = event.deltaY > 0 ? -0.1 : 0.1
  const newScale = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, zoomScale.value + delta * zoomScale.value))

  // Zoom toward cursor position
  if (newScale !== zoomScale.value) {
    const container = mediaContainerRef.value
    const rect = container.getBoundingClientRect()
    const cursorX = event.clientX - rect.left - rect.width / 2
    const cursorY = event.clientY - rect.top - rect.height / 2

    const scaleFactor = newScale / zoomScale.value
    panX.value = cursorX - (cursorX - panX.value) * scaleFactor
    panY.value = cursorY - (cursorY - panY.value) * scaleFactor

    zoomScale.value = newScale
    clampPan()
  }
}

// Mouse pan handlers
function startPan(event) {
  // Touch has its own pinch/pan handlers and edge-gesture ownership. Pointer
  // capture here would suppress touchstart before the drawer can claim it.
  if (event.pointerType === 'touch') return
  if (zoomScale.value <= 1 && event.button !== 1) return
  if (event.button !== 0 && event.button !== 1) return // Left or middle mouse button

  isPanning.value = true
  panStart.value = { x: event.clientX, y: event.clientY }
  lastPan.value = { x: panX.value, y: panY.value }
  event.target.setPointerCapture(event.pointerId)
  event.preventDefault()
}

function doPan(event) {
  if (!isPanning.value) return

  const dx = event.clientX - panStart.value.x
  const dy = event.clientY - panStart.value.y

  panX.value = lastPan.value.x + dx
  panY.value = lastPan.value.y + dy
  clampPan()
}

function endPan(event) {
  if (isPanning.value && event.target.hasPointerCapture?.(event.pointerId)) {
    event.target.releasePointerCapture(event.pointerId)
  }
  isPanning.value = false
}

// Touch pinch-to-zoom handlers
function getTouchDistance(touches) {
  const dx = touches[0].clientX - touches[1].clientX
  const dy = touches[0].clientY - touches[1].clientY
  return Math.sqrt(dx * dx + dy * dy)
}

function getTouchCenter(touches) {
  return {
    x: (touches[0].clientX + touches[1].clientX) / 2,
    y: (touches[0].clientY + touches[1].clientY) / 2
  }
}

let drawerEdgeGesture = false
function handleTouchStart(event) {
  drawerEdgeGesture = slideshowCompact.value && isDrawerEdgeTouch(event)
  slideshowSwipe.start(event)
  if (drawerEdgeGesture) return
  if (!pictureGesturesEnabled()) return
  if (event.touches.length === 2) {
    // Pinch start: fetch the sharper tier now, before the fingers spread.
    event.preventDefault()
    ensureHeroTier(Math.max(2, zoomScale.value * 2))
    touchStartDistance.value = getTouchDistance(event.touches)
    touchStartScale.value = zoomScale.value
    touchStartCenter.value = getTouchCenter(event.touches)
    lastTouchCenter.value = touchStartCenter.value
    isTouchPanning.value = false
  } else if (event.touches.length === 1 && zoomScale.value > 1) {
    // Single finger pan when zoomed
    event.preventDefault()
    isTouchPanning.value = true
    lastTouchCenter.value = { x: event.touches[0].clientX, y: event.touches[0].clientY }
    lastPan.value = { x: panX.value, y: panY.value }
  }
}

function handleTouchMove(event) {
  if (drawerEdgeGesture) return
  slideshowSwipe.move(event)
  if (!pictureGesturesEnabled()) return
  if (event.touches.length === 2) {
    // Pinch zoom
    event.preventDefault()

    const currentDistance = getTouchDistance(event.touches)
    const currentCenter = getTouchCenter(event.touches)

    // Calculate new scale
    const scale = currentDistance / touchStartDistance.value
    const newScale = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, touchStartScale.value * scale))

    if (newScale !== zoomScale.value) {
      const container = mediaContainerRef.value
      if (container) {
        const rect = container.getBoundingClientRect()
        const centerX = touchStartCenter.value.x - rect.left - rect.width / 2
        const centerY = touchStartCenter.value.y - rect.top - rect.height / 2

        const scaleFactor = newScale / zoomScale.value
        panX.value = centerX - (centerX - panX.value) * scaleFactor
        panY.value = centerY - (centerY - panY.value) * scaleFactor
      }

      zoomScale.value = newScale
    }

    // Pan during pinch
    const dx = currentCenter.x - lastTouchCenter.value.x
    const dy = currentCenter.y - lastTouchCenter.value.y
    panX.value += dx
    panY.value += dy
    lastTouchCenter.value = currentCenter

    clampPan()
  } else if (event.touches.length === 1 && isTouchPanning.value) {
    // Single finger pan
    event.preventDefault()

    const touch = event.touches[0]
    const dx = touch.clientX - lastTouchCenter.value.x
    const dy = touch.clientY - lastTouchCenter.value.y

    panX.value = lastPan.value.x + dx
    panY.value = lastPan.value.y + dy
    clampPan()
  }
}

function handleTouchEnd(event) {
  if (drawerEdgeGesture) {
    if (!event.touches.length) drawerEdgeGesture = false
    return
  }
  slideshowSwipe.end(event)
  if (!pictureGesturesEnabled()) return
  if (event.touches.length < 2) {
    touchStartDistance.value = 0

    if (event.touches.length === 1 && zoomScale.value > 1) {
      // Switch to single-finger pan mode
      isTouchPanning.value = true
      lastTouchCenter.value = { x: event.touches[0].clientX, y: event.touches[0].clientY }
      lastPan.value = { x: panX.value, y: panY.value }
    } else {
      isTouchPanning.value = false
    }
  }
}

// Double-tap to reset zoom; on phones a single tap toggles full screen once
// the double-tap window has passed without a second tap.
let lastTapTime = 0
let singleTapTimer = null
function handleDoubleTap(event) {
  if (!pictureGesturesEnabled()) return
  if (slideshowSwipe.suppressClick() || event.target?.closest?.('button, a, input, [role="slider"], [data-slideshow-interactive]')) return
  const now = Date.now()
  if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null }
  if (now - lastTapTime < 300) {
    // Double tap detected
    if (zoomScale.value > 1) {
      resetZoom()
    } else {
      // Zoom in to 2x centered on tap point
      const container = mediaContainerRef.value
      if (container) {
        const rect = container.getBoundingClientRect()
        const tapX = event.clientX - rect.left - rect.width / 2
        const tapY = event.clientY - rect.top - rect.height / 2

        zoomScale.value = 2
        panX.value = -tapX
        panY.value = -tapY
        clampPan()
      }
    }
    lastTapTime = 0
  } else {
    lastTapTime = now
    if (zoomScale.value > 1) return
    // A tap on a video plays or pauses it. Immersive phone view keeps its
    // tap-to-exit, since it has no other way out.
    const toggleVideo = isVideo.value && !(slideshowCompact.value && compactImmersive.value)
    if (toggleVideo || slideshowCompact.value) {
      singleTapTimer = setTimeout(() => {
        singleTapTimer = null
        if (toggleVideo) shownTransport.value.togglePlayback()
        else compactImmersive.value = !compactImmersive.value
      }, 300)
    }
  }
}

function cancelSlideshowTouch(event) {
  slideshowSwipe.cancel()
  handleTouchEnd(event)
}

function suppressSlideshowSwipeClick(event) {
  if (!slideshowSwipe.suppressClick()) return
  event.preventDefault()
  event.stopPropagation()
}

// Reconcile the slideshow total against the parent's authoritative count after a
// removal. Only the pageProvider/generate-forever path (ToolView) needs this: its
// parent count (totalCompletedCount) is capped at 50 and refilled from a backlog, so
// deleting an older image often does NOT lower it. Decrementing localTotalCount
// locally there made the count drift down permanently as `media_deleted` events
// arrived during generation — causing the visible count to tick down, spurious index
// clamps (the image "advancing" on its own), and eventually localTotalCount<=0 ->
// close() (the slideshow dismissing itself). Snapping to the parent count on the next
// tick (after the parent's reactive count settles) keeps it correct in every case.
async function reconcilePageProviderTotal() {
  await nextTick()
  localTotalCount.value = props.totalCount
  if (localTotalCount.value <= 0) {
    close()
    return
  }
  if (currentIndex.value >= localTotalCount.value) {
    currentIndex.value = localTotalCount.value - 1
  }
}

// Adjust the slideshow total after `removedCount` item(s) were removed.
// pageProvider path: the parent count is authoritative (capped/refilled), so reconcile
// to it rather than decrementing locally. mediaList path: keep the immediate optimistic
// decrement; the effectiveTotal watch reconciles it (that count is not capped).
function applyRemovalToCount(removedCount) {
  if (!props.mediaList) {
    void reconcilePageProviderTotal()
    return
  }
  localTotalCount.value -= removedCount
  if (localTotalCount.value <= 0) {
    close()
    return
  }
  if (currentIndex.value >= localTotalCount.value) {
    currentIndex.value = localTotalCount.value - 1
  }
}

function removeMediaIdsFromCache(removedIds, removedPayloadIds = new Set()) {
  evictSlideshowCaches(
    {
      itemsCache,
      metadataCache,
      decodedImageCache: { keys: decodedImageUrls },
      evictDecodedImage,
      warmedVideoCache,
      assetHeadOverrides,
      reconciledAssetHeads,
      directItemUpdates,
      sourceViewStack,
      displayItem,
      itemIdentity,
      itemPayloadId,
    },
    removedIds,
    removedPayloadIds,
  )
}

function pruneLiveQueueForRemovedMediaIds(removedIds) {
  if (!props.autoAdvanceOnNew || removedIds.size === 0 || liveAdvanceQueue.value.length === 0) return

  const removedKeys = new Set()
  const collectRemovedKey = (item) => {
    if (!item || !removedIds.has(itemIdentity(item))) return
    const key = getLiveItemKey(item)
    if (key != null) removedKeys.add(key)
  }

  collectRemovedKey(displayItem.value)
  for (const item of itemsCache.value.values()) {
    collectRemovedKey(item)
  }

  if (removedKeys.size === 0) return

  const oldHead = liveAdvanceQueue.value[0]
  liveAdvanceQueue.value = liveAdvanceQueue.value.filter(key => !removedKeys.has(key))
  if (liveAdvanceQueue.value[0] !== oldHead) {
    liveAdvanceEpoch++
  }
}

async function replaceDisplayedItemAfterRemoval(removedIds) {
  // Inside a set or grid the screen shows a member; the container views decide
  // what replaces it (pruneContainerViewsForAssets), not the list behind them.
  if (!displayItem.value || !removedIds.has(itemIdentity(displayItem.value)) || isViewingSet.value || isViewingGrid.value) {
    scheduleAdvance()
    return
  }

  liveAdvanceEpoch++
  displayItem.value = null
  mediaLoaded.value = false
  currentMediaId.value = null
  visibleFaceOverlays.value.clear()

  await nextTick()
  if (localTotalCount.value <= 0) return

  const nextIndex = Math.max(0, Math.min(currentIndex.value, localTotalCount.value - 1))
  currentIndex.value = nextIndex
  await ensureItemLoaded(getActualIndex(nextIndex))

  const replacement = baseCurrentItem.value
  if (itemIdentity(replacement)) {
    dropLiveQueueKey(getLiveItemKey(replacement))
    const identity = itemIdentity(replacement)
    currentMediaId.value = identity
    emit('update:currentMediaId', identity)
    applyDisplayItem(replacement)
  }
  scheduleAdvance()
}

function handleRemovedMediaIdsLocally(removedIds, removedPayloadIds = new Set()) {
  pruneLiveQueueForRemovedMediaIds(removedIds)
  removeMediaIdsFromCache(removedIds, removedPayloadIds)
  void replaceDisplayedItemAfterRemoval(removedIds)
}

// --- Container members -------------------------------------------------------
//
// Delete acts on the image, never on the layout; each container shows the hole
// its own way. A set drops the member and moves on, a grid keeps an empty cell,
// and a built document (contact sheet, sprite, package) keeps its parts.

// Set members carry their membership row so Delete and Remove from set can
// name it. Linked members keep their Asset identity; embedded ones have none.
function setMembersFromContent(data) {
  return (data?.items || [])
    .filter(item => item.resolved)
    .map(item => ({ ...item.resolved, member_id: item.member_id ?? null }))
}

function containerMemberKey(item) {
  if (!item) return null
  return hasAssetIdentity(item) ? `asset:${itemIdentity(item)}` : `media:${itemPayloadId(item)}`
}

// Drop members from the open set. The slide on screen stays unless it went:
// then the next one shows (the previous when it was last), and a set left
// empty closes.
function dropSetMembers(shouldDrop) {
  const view = currentSetView.value
  if (!view) return false
  const before = view.items
  const kept = before.filter(item => !shouldDrop(item))
  if (kept.length === before.length) return false
  const droppedBefore = before.slice(0, setViewIndex.value).filter(shouldDrop).length
  view.items = kept
  if (kept.length === 0) {
    exitSetView()
    return true
  }
  setViewIndex.value = Math.min(Math.max(setViewIndex.value - droppedBefore, 0), kept.length - 1)
  return true
}

// A grid keeps its layout: the cell empties, rows, columns and headers stay.
// An open cell that empties goes back to the grid, which shows the hole.
function clearGridCells(shouldClear) {
  let changed = false
  gridViewStack.value = gridViewStack.value.map(entry => {
    if (!entry.cellMap) return entry
    const cellMap = new Map(entry.cellMap)
    let hit = false
    for (const [key, cell] of cellMap.entries()) {
      if (cell?.resolved && shouldClear(cell.resolved)) {
        cellMap.set(key, { ...cell, resolved: null })
        hit = true
      }
    }
    if (!hit) return entry
    changed = true
    return { ...entry, cellMap }
  })
  if (changed && isViewingGrid.value && !getGridCellContent(gridViewRow.value, gridViewCol.value)?.resolved) {
    exitGridView()
  }
  return changed
}

// Returns the ids that were members of an open set or grid.
function pruneContainerViewsForAssets(assetIds) {
  const ids = new Set(assetIds)
  const gone = item => hasAssetIdentity(item) && ids.has(itemIdentity(item))
  const members = new Set()
  for (const item of currentSetView.value?.items || []) if (gone(item)) members.add(itemIdentity(item))
  for (const entry of gridViewStack.value) {
    for (const cell of entry.cellMap?.values() || []) if (cell?.resolved && gone(cell.resolved)) members.add(itemIdentity(cell.resolved))
  }
  dropSetMembers(gone)
  clearGridCells(gone)
  return members
}

// Members trashed from inside a set or grid, until their removal events land,
// so those events are not taken for a slide leaving the list behind the
// container. Keyed asset id → the action that excluded it; a timer clears
// only its own entry.
const containerMemberRemovals = new Map()

// Re-read the open set or grid (a restore can bring a member back into its slot).
// Stack entries are replaced whenever an Asset head changes, so a reply is
// matched to the view by the payload it was asked for, not by object identity.
async function refreshContainerViews() {
  const setMediaId = currentSetView.value?.setMediaId
  if (setMediaId) {
    try {
      const { data } = await axios.get(`/api/media/${setMediaId}/content`)
      const setView = currentSetView.value
      if (setView?.setMediaId !== setMediaId) return
      const onScreen = containerMemberKey(setView.items[setViewIndex.value])
      const items = setMembersFromContent(data)
      if (items.length === 0) {
        exitSetView()
      } else {
        setView.items = items
        const index = items.findIndex(item => containerMemberKey(item) === onScreen)
        setViewIndex.value = index >= 0 ? index : Math.min(setViewIndex.value, items.length - 1)
      }
    } catch (error) {
      console.error('Failed to refresh set content:', error)
    }
  }
  const gridMediaId = currentGridView.value?.gridMediaId
  if (gridMediaId) {
    try {
      const { data } = await axios.get(`/api/media/${gridMediaId}/content`)
      const index = gridViewStack.value.length - 1
      const gridView = gridViewStack.value[index]
      if (gridView?.gridMediaId !== gridMediaId) return
      // Different rows or columns: the grid itself has to work out what shows.
      if (gridLayout(data) !== gridView.layout) {
        exitGridView()
        return
      }
      const cellMap = new Map()
      for (const cell of data.cells || []) {
        const row = gridView.shownRows.indexOf(cell.row)
        const col = gridView.shownCols.indexOf(cell.col)
        if (row >= 0 && col >= 0) cellMap.set(`${row}-${col}`, { ...cell, row, col })
      }
      const next = [...gridViewStack.value]
      next[index] = { ...gridView, cells: [...cellMap.values()], cellMap }
      gridViewStack.value = next
      // The open cell may be the one that emptied: show the grid's hole instead.
      if (isViewingGrid.value && !getGridCellContent(gridViewRow.value, gridViewCol.value)?.resolved) exitGridView()
    } catch (error) {
      console.error('Failed to refresh grid content:', error)
    }
  }
}

// The set or grid itself moved to a new Revision (a member removed or put back
// here or elsewhere): follow its new payload.
function followContainerRevision(assetId, mediaId) {
  if (!assetId || !mediaId) return
  let changed = false
  for (const entry of setViewStack.value) {
    if (entry.setAssetId === assetId && entry.setMediaId !== mediaId) {
      entry.setMediaId = mediaId
      changed = true
    }
  }
  gridViewStack.value = gridViewStack.value.map(entry => {
    if (entry.gridAssetId !== assetId || entry.gridMediaId === mediaId) return entry
    changed = true
    return { ...entry, gridMediaId: mediaId }
  })
  if (changed) void refreshContainerViews()
}

// Which container the item is a member of, from this slideshow's point of view.
function containerMemberContext(item) {
  if (!item) return null
  if (props.containerType) return { type: props.containerType, embedded: false }
  if (isViewingGrid.value && currentGridView.value) {
    const cell = getGridCellContent(gridViewRow.value, gridViewCol.value)
    if (cell?.resolved && itemPayloadId(cell.resolved) === itemPayloadId(item)) {
      return { type: 'grid', embedded: !hasAssetIdentity(cell.resolved), assetId: currentGridView.value.gridAssetId, memberId: cell.member_id ?? null, member: cell.resolved }
    }
    return null
  }
  if (isViewingSet.value && currentSetView.value) {
    const member = currentSetView.value.items.find(entry => itemPayloadId(entry) === itemPayloadId(item))
    if (member) {
      return { type: 'set', embedded: !hasAssetIdentity(member), assetId: currentSetView.value.setAssetId, memberId: member.member_id ?? null, member }
    }
  }
  return null
}

// Take a member out of the set or grid by committing a Revision without it,
// with an Undo that brings that Revision's members back.
async function removeMemberFromContainer(context, { label }) {
  if (!context?.assetId || !context.memberId) {
    addToast('This item can’t be removed here', 'error')
    return
  }
  const memberKey = containerMemberKey(context.member)
  let result
  try {
    result = await removeContainerMember(context.assetId, context.memberId)
  } catch (error) {
    console.error('Failed to remove member:', error)
    addToast(error?.response?.data?.detail || 'Could not remove it', 'error')
    return
  }
  if (context.type === 'set') dropSetMembers(item => containerMemberKey(item) === memberKey)
  else clearGridCells(item => containerMemberKey(item) === memberKey)
  followContainerRevision(context.assetId, result.media_id)
  let undoing = false
  addToast(label, 'info', 8000, {
    label: 'Undo',
    onClick: async () => {
      if (undoing) return
      undoing = true
      try {
        const reverted = await revertContainerMembers(context.assetId, result.previous_revision_id, result.revision_id)
        followContainerRevision(context.assetId, reverted.media_id)
      } catch (error) {
        undoing = false
        addToast(error?.response?.status === 409 ? 'It changed since; can’t undo' : 'Could not undo', 'error')
      }
    },
  })
}

// Remove from set: this set only; the Asset stays in the library.
function removeFromCurrentSet(item) {
  const context = containerMemberContext(item)
  if (context?.type !== 'set' || context.embedded) return
  void removeMemberFromContainer(context, { label: 'Removed from set' })
}

async function deleteContainerMember(context, { permanent = false } = {}) {
  if (context.type !== 'set' && context.type !== 'grid') return // parts of a built document
  if (context.embedded) {
    await removeMemberFromContainer(context, { label: context.type === 'set' ? 'Removed from set' : 'Cleared cell' })
    return
  }
  // A linked member is an Asset of its own: it goes to Trash (with Undo) and
  // leaves a hole. It leaves the view at once, so a second Delete acts on the
  // next slide; the asset_trashed event updates the list behind the set.
  const assetId = itemIdentity(context.member)
  if (trashInFlightIds.has(assetId)) return
  trashInFlightIds.add(assetId)
  const removal = {}
  containerMemberRemovals.set(assetId, removal)
  // A permanent delete sends a second removal event when the queue purges the
  // asset, which can be long after Trash; keep the member exclusion until then.
  if (!permanent) {
    setTimeout(() => {
      if (containerMemberRemovals.get(assetId) === removal) containerMemberRemovals.delete(assetId)
    }, 10000)
  }
  pruneContainerViewsForAssets([assetId])
  try {
    await trashAsset(assetId, permanent)
  } catch (error) {
    console.error('Failed to delete media:', error)
    addToast('Failed to move item to trash', 'error')
    void refreshContainerViews()
  } finally {
    trashInFlightIds.delete(assetId)
  }
}

// Only an Asset has a Trash to skip: not an embedded container member, not
// bare Media.
function currentItemCanSkipTrash() {
  if (!currentItem.value || props.containerType) return false
  const memberContext = containerMemberContext(currentItem.value)
  if (memberContext) return !memberContext.embedded && (memberContext.type === 'set' || memberContext.type === 'grid')
  return !!currentAssetId.value
}

async function handleDeleteCurrentItem({ permanent = false } = {}) {
  if (!currentItem.value) return
  if (props.containerType) return
  const memberContext = containerMemberContext(currentItem.value)
  if (memberContext) {
    await deleteContainerMember(memberContext, { permanent })
    return
  }

  // In the Tool View a result that became a version is trashed as that
  // version: it leaves its item as an item of its own first.
  const item = currentItem.value
  if (resultTrashTarget && hasAssetIdentity(item)) {
    let target
    try {
      target = await resultTrashTarget(itemPayloadId(item), assetIdOf(item))
    } catch {
      target = null
    }
    if (target == null) return
    // Name the result by the item it is now, so only it is removed below.
    if (target !== assetIdOf(item)) item.asset_id = target
  }

  const deletedId = itemIdentity(item)
  if (trashInFlightIds.has(deletedId)) return
  trashInFlightIds.add(deletedId)
  const removedIds = new Set([deletedId])

  try {
    // Mark as being deleted by us so websocket handler skips it
    deletingItemIds.value.add(deletedId)

    // Delete the item via API
    if (hasAssetIdentity(item)) await trashAsset(assetIdOf(item), permanent)
    else await deleteMedia(itemPayloadId(item))

    // Mark as locally removed so strip skips it
    localRemovedIds.value = new Set([...localRemovedIds.value, deletedId])

    // Also update shared mediaList so grid sees the removal
    if (props.mediaList) {
      props.mediaList.removeItem(deletedId)
    }

    // Reconcile the total (and close/clamp if needed). On the pageProvider path this
    // snaps to the authoritative parent count; otherwise stay at the same index and
    // the next item will appear here.
    applyRemovalToCount(1)
    handleRemovedMediaIdsLocally(removedIds)

  } catch (error) {
    console.error('Failed to delete media:', error)
    addToast('Failed to move item to trash', 'error')
  } finally {
    trashInFlightIds.delete(deletedId)
    // Clean up after a delay to ensure websocket has processed
    setTimeout(() => {
      deletingItemIds.value.delete(deletedId)
    }, 2000)
  }
}

// Unsaved control changes become a version first, so every file that leaves
// has a version behind it. A save already on its way is waited for, not
// repeated. Answers the new version to export, whatever is on screen by then;
// null when nothing was saved; false when the save failed.
async function saveControlsFirst() {
  if (production.editor.value?.dirty.value) {
    const pinned = currentPayloadItem.value
    const saved = await saveProduction()
    if (!saved) return saved
    const fresh = await getMediaItem(saved.media_id).catch(() => null)
    return { ...(fresh || pinned), id: saved.media_id }
  }
  if (!heroControls.dirty.value) return null
  const pinned = currentPayloadItem.value
  const joined = heroControls.saving.value
  try {
    const saved = await heroControls.save()
    if (!saved) return null
    if (!joined) addToast(`Saved version ${saved.revision_number}`, 'success')
    const fresh = await getMediaItem(saved.media_id).catch(() => null)
    return { ...(fresh || pinned), id: saved.media_id }
  } catch (error) {
    if (!joined) addToast(error?.response?.data?.detail || 'Could not save', 'error')
    return false
  }
}

async function downloadMedia() {
  if (!currentPayloadId.value) return
  const saved = await saveControlsFirst()
  if (saved === false) return
  if (saved) exportTargetOverride.value = saved
  showExportModal.value = true
}

function handlePrint() {
  if (!currentItem.value) return
  const item = currentItem.value
  const imageUrl = isImageFormat(item.file_format)
    ? getMediaFileUrl(currentPayloadId.value)
    : getThumbnailUrl(item.file_hash || currentPayloadId.value, 512)
  printAssetDetail(currentPayloadItem.value, imageUrl)
}

function isImageFormat(format) {
  if (!format) return false
  const imageFormats = ['jpeg', 'jpg', 'png', 'gif', 'webp', 'bmp', 'tiff', 'svg', 'avif', 'heic', 'heif']
  return imageFormats.includes(format.toLowerCase())
}

function handleEditImage(mediaId = null, exactVersion = false) {
  if (slideshowCompact.value) showSidebar.value = false
  compactMoreOpen.value = false
  const targetMediaId = mediaId || currentPayloadId.value
  if (!targetMediaId) return
  if (mediaId == null || mediaId === currentPayloadId.value ? isVideo.value : false) {
    void openVideoEditor(targetMediaId, videoEditHost)
    return
  }
  // An older version on screen is the one to edit, not the item's current one.
  void openImageEditor(router, targetMediaId, ownerProjectId.value, {
    exactVersion: exactVersion || isViewingSource.value || currentItem.value?._exactPayload === true,
  })
}

// Exporting a specific version routes through the same Export modal as the
// current payload, just aimed at that revision's media instead.
function downloadVersion(media) {
  if (!media?.id) return
  exportTargetOverride.value = media
  showExportModal.value = true
}

function closeExportModal() {
  showExportModal.value = false
  exportTargetOverride.value = null
}

function handleViewLineage() {
  if (!currentPayloadId.value) return
  router.push({ name: 'lineage', params: { mediaId: currentPayloadId.value } })
}

// A restored item is leaving the Trash view: drop it from the strip, the
// shared grid list and the total (closing/clamping if needed).
function removeRestoredItemLocally(restoredId) {
  localRemovedIds.value = new Set([...localRemovedIds.value, restoredId])
  if (props.mediaList) {
    props.mediaList.removeItem(restoredId)
  }
  applyRemovalToCount(1)
  handleRemovedMediaIdsLocally(new Set([restoredId]))
}

async function handleRestoreCurrentItem() {
  if (!currentItem.value) return

  const restoredId = itemIdentity(currentItem.value)

  try {
    // Mark as being handled by us so websocket handler skips it
    deletingItemIds.value.add(restoredId)

    // Restore the item via API
    if (currentAssetId.value) await restoreAsset(currentAssetId.value)
    else await restoreFromTrash(currentPayloadId.value)

    removeRestoredItemLocally(restoredId)
  } catch (error) {
    console.error('Failed to restore media:', error)
    addToast('Failed to restore item', 'error')
  } finally {
    setTimeout(() => {
      deletingItemIds.value.delete(restoredId)
    }, 2000)
  }
}

async function handlePermanentDeleteCurrentItem() {
  if (!currentItem.value) return

  const deletedId = itemIdentity(currentItem.value)

  try {
    if (currentAssetId.value) await permanentlyDeleteAsset(currentAssetId.value)
    else await permanentlyDeleteMedia(currentPayloadId.value)
    addToast('Deleted 1 item permanently', 'info')

  } catch (error) {
    console.error('Failed to permanently delete media:', error)
    addToast('Failed to permanently delete item', 'error')
  }
}

// An element's outputs in the library: from the info panel (asset id) or the ⋯ sheet.
// Close first: a library reload asked for while the slideshow is open is
// deferred, and closing would then drop it.
async function showWhatItMade(elementAssetId) {
  const assetId = elementAssetId ?? await elementAssetIdOf(currentPayloadId.value)
  if (assetId == null) return
  close()
  await showMadeWith(assetId)
}

function findSimilar() {
  if (!currentItem.value) return

  // Set global filter state with current item for display
  setSimilarFilter(currentPayloadId.value, currentPayloadItem.value)

  // If already on Browse, close slideshow; otherwise navigate (which will unmount it)
  if (router.currentRoute.value.name === 'browse') {
    close()
  } else {
    router.push({ name: 'browse' })
  }
}

// "Use these settings": open the step's tool with exactly what it ran with.
// `settings` is a ProvenanceSettings from utils/mediaProvenance.
async function viewInTool(settings) {
  if (!settings?.toolId) return

  const toolId = settings.toolId
  // A tool that is gone has no page to open: say so and stay on the picture.
  // Any other failure is the tool page's own to show and retry.
  try {
    await getProviderTool(toolId, { fresh: true })
  } catch (error) {
    if (error?.response?.status === 404) {
      addToast('That tool is no longer available', 'error')
      return
    }
  }
  const params = settings.parameters || {}

  // A flat generation config in the /config-from-media shape that
  // parseGenerationConfig (ToolView's pending-generation handoff) reads.
  const config = {
    ...params,
    prompt: settings.prompt || '',
    negative_prompt: settings.negativePrompt || params.negative_prompt || '',
    generator_name: settings.generator,
    model_name: settings.model,
    source_inputs: settings.sourceInputs || [],
    // The elements it was made with get their images and LoRAs back on the tool.
    ...(settings.elements ? { elements: settings.elements } : {}),
    input_media_id: settings.mediaId,
    // Exact reproduction: ToolView applies the recorded seed and locks it.
    preserve_seed: true,
    source_tool_id: toolId,
  }

  // Target the most-recent open instance of the tool (or a fresh one) in the
  // current project context, and write the handoff under the matching
  // instance-scoped key — ToolView.vue's loadPendingGeneration() reads
  // scopedToolId(tool) + 'pending_generation'.
  const projectId = useWorkingContext().activeProjectId.value
  const { resolveToolInstance } = useWorkspaceTabs()
  const { instanceId } = resolveToolInstance(toolId, projectId)
  const storageKey = makeToolDbKey(toolInstanceScopedId(toolId, projectId, instanceId), 'pending_generation')
  sessionStorage.setItem(storageKey, JSON.stringify(config))

  // Navigate to the tool (use timestamp to force route change detection for KeepAlive'd components)
  router.push(toolInstanceRoute(toolId, projectId, instanceId, { loadGeneration: Date.now().toString() }))
}

// The flow run this media came out of.
function openFlowFromInfo(flowId) {
  if (flowId == null) return
  router.push({ name: 'flow', params: { id: String(flowId) } })
}

// Project picker state
const projectPickerSearch = ref(null)
const projectPickerQuery = ref('')
const projectPickerLoading = ref(false)
const projectPickerAllProjects = ref([])
const projectPickerMembership = ref(new Set())
const projectPickerBusy = ref(new Set())

const filteredPickerProjects = computed(() => {
  const q = projectPickerQuery.value.trim().toLowerCase()
  if (!q) return projectPickerAllProjects.value
  return projectPickerAllProjects.value.filter(p => (p.name || '').toLowerCase().includes(q))
})

async function addToProject() {
  if (!currentItem.value) return
  showProjectPicker.value = true
  projectPickerQuery.value = ''
  projectPickerLoading.value = true
  projectPickerMembership.value = new Set(mediaProjects.value.map(p => p.id))
  try {
    projectPickerAllProjects.value = await getProjects()
  } catch (err) {
    console.error('Failed to load projects:', err)
  } finally {
    projectPickerLoading.value = false
  }
  await nextTick()
  if (allowsAutofocus.value) projectPickerSearch.value?.focus()
}

async function toggleProjectMembership(projectId, checked) {
  if (!currentItem.value) return
  projectPickerBusy.value.add(projectId)
  try {
    if (checked) {
      if (currentAssetId.value) await addAssetsToProject(projectId, [currentAssetId.value])
      else await addMediaToProject(projectId, [currentPayloadId.value])
      projectPickerMembership.value.add(projectId)
    } else {
      if (currentAssetId.value) await removeAssetFromProject(currentAssetId.value, projectId)
      else await removeMediaFromProject(projectId, currentPayloadId.value)
      projectPickerMembership.value.delete(projectId)
    }
    announceProjectAssetsChanged({
      project_id: projectId,
      asset_ids: currentAssetId.value ? [currentAssetId.value] : [],
      media_ids: currentPayloadId.value ? [currentPayloadId.value] : [],
      action: checked ? 'added' : 'removed',
    })
    // Refresh the info panel list
    invalidateMetadataCache(itemIdentity(currentItem.value))
    mediaProjects.value = currentAssetId.value
      ? await getAssetProjects(currentAssetId.value)
      : (await axios.get(`/api/media/${currentPayloadId.value}/projects`)).data
  } catch (err) {
    console.error('Failed to toggle project membership:', err)
    // Revert checkbox
    if (checked) {
      projectPickerMembership.value.delete(projectId)
    } else {
      projectPickerMembership.value.add(projectId)
    }
  } finally {
    projectPickerBusy.value.delete(projectId)
  }
}

function closeProjectPicker() {
  showProjectPicker.value = false
}

function navigateToProject(projectId) {
  router.push({ name: 'project-overview', params: { id: projectId } })
  close()
}

async function removeFromProject(projectId) {
  if (!currentItem.value) return
  try {
    if (currentAssetId.value) await removeAssetFromProject(currentAssetId.value, projectId)
    else await removeMediaFromProject(projectId, currentPayloadId.value)
    invalidateMetadataCache(itemIdentity(currentItem.value))
    mediaProjects.value = currentAssetId.value
      ? await getAssetProjects(currentAssetId.value)
      : (await axios.get(`/api/media/${currentPayloadId.value}/projects`)).data
  } catch (err) {
    console.error('Failed to remove from project:', err)
  }
}

async function removeFromCollection(collectionId) {
  if (!currentItem.value) return
  try {
    // Find the collection section this media belongs to
    const collectionData = await axios.get(`/api/collections/${collectionId}`)
    const sections = collectionData.data?.sections || []
    for (const section of sections) {
      const items = section.items || []
      if (items.some(item => assetIdOf(item) === itemIdentity(currentItem.value))) {
        if (currentAssetId.value) await removeAssetFromCollectionSection(section.id, currentAssetId.value)
        else await axios.delete(`/api/collections/sections/${section.id}/items/${currentPayloadId.value}`)
        break
      }
    }
    invalidateMetadataCache(itemIdentity(currentItem.value))
    mediaCollections.value = currentAssetId.value
      ? await getAssetCollections(currentAssetId.value)
      : (await axios.get(`/api/media/${currentPayloadId.value}/collections`)).data
  } catch (err) {
    console.error('Failed to remove from collection:', err)
  }
}

function addToCollection() {
  if (!currentItem.value) return
  showCollectionPicker.value = true
}

async function handleCollectionAdded() {
  showCollectionPicker.value = false
  // Reload collections to show the newly added collection
  if (currentItem.value) {
    // Invalidate cache for this item so fresh data is fetched
    invalidateMetadataCache(itemIdentity(currentItem.value))
    if (currentAssetId.value) mediaCollections.value = await getAssetCollections(currentAssetId.value)
    else await fetchMediaCollections(currentPayloadId.value)
  }
}

function navigateToCollection(collectionId) {
  router.push({ name: 'collection-detail', params: { id: collectionId } })
  close()
}

function filterByTag(tagId) {
  const route = router.currentRoute.value
  const isProjectRoute = route.matched.some(r => r.path.startsWith('/projects/:id'))
  const projectId = route.params.id
  // A project's Assets keeps its own filters.
  if (isProjectRoute && projectId) useBrowseFilters(`project-${projectId}`).setTagFilter(tagId)
  else setTagFilter(tagId)

  if (isProjectRoute && projectId) {
    if (route.name === 'project-assets') {
      close()
    } else {
      router.push({ name: 'project-assets', params: { id: projectId } })
    }
  } else {
    if (route.name === 'browse') {
      close()
    } else {
      router.push({ name: 'browse' })
    }
  }
}

function manageTags() {
  // TODO: Open a proper "Manage Tags" dialog
  // For now this is a placeholder - the inline editor handles add/remove directly
  console.log('Manage tags clicked - dialog TBD')
}

// Handle tags saved from info panel
async function handleTagsSaved(mediaId) {
  // Fetch updated media item to get the latest tags
  const response = await axios.get(`/api/media/${mediaId}`)
  applyMediaPatchToLocalState(mediaId, { tags: response.data.tags })
}

// Handle tags updated from inline editor (no redundant fetch needed)
function handleTagsUpdated(mediaId, tags) {
  applyMediaPatchToLocalState(mediaId, { tags })
}

// Handle compare with source - emit to parent with both IDs
function handleCompareWithSource(sourceMediaId) {
  console.log('[SlideshowMode] handleCompareWithSource called with:', sourceMediaId, 'currentItem:', currentItem.value?.id)
  if (!currentItem.value) {
    console.log('[SlideshowMode] currentItem is null, returning early')
    return
  }
  console.log('[SlideshowMode] emitting compare-with-source with:', { leftMediaId: sourceMediaId, rightMediaId: currentPayloadId.value })
  emit('compare-with-source', {
    leftMediaId: sourceMediaId,
    rightMediaId: currentPayloadId.value
  })
}

async function navigateToSourceMedia(mediaId) {
  // Fetch the media item and push onto view stack
  try {
    const item = await getMediaItem(mediaId)
    if (item) {
      sourceViewStack.value.push({
        item,
        returnToIndex: currentIndex.value
      })
    }
  } catch (e) {
    console.error('Failed to load media item:', e)
  }
}

function goBackFromSource() {
  if (sourceViewStack.value.length > 0) {
    sourceViewStack.value.pop()
    // Re-arm the advance engine now that the sub-view is closed.
    scheduleAdvance()
  }
}

// Drag and drop handler for thumbnail strip
function handleStripDragStart(event, item) {
  if (!item) return

  // Create a smaller drag preview image
  const thumbnailUrl = getThumbnailUrl(item.file_hash, 128)
  const fileFormat = item.file_format || ''
  const itemIsVideo = ['mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'].includes(fileFormat.toLowerCase())
  const mediaId = itemPayloadId(item)
  if (!mediaId) return
  createDragPreview(event, thumbnailUrl, mediaId, fileFormat, itemIsVideo)
  if (hasAssetIdentity(item)) {
    event.dataTransfer?.setData('application/x-stimma-assets', JSON.stringify({
      items: [{
        asset_id: itemIdentity(item),
        revision_id: item.revision_id ?? null,
        media_id: mediaId,
      }],
    }))
  }
}

// Drag and drop handler.
//
// A plain drag is an *in-app transfer* (HTML5): it carries the media id so it
// can be dropped onto the sidebar, chats, tools, pickers, etc. Holding ⌥
// (Option) instead drags the *real file* out to Finder/desktop via the native
// Tauri drag. Native OS drag and HTML5 drag are mutually exclusive on
// WKWebView, so the modifier picks the lane synchronously up front rather than
// trying (and failing) to do both on one gesture.
async function handleDragStart(event) {
  if (!currentItem.value) return

  if (isDesktop.value && event.altKey && currentItem.value.file_path) {
    await desktopDragStart(event, currentPayloadId.value, currentItem.value.file_path)
    return
  }

  // Plain drag → in-app transfer. createDragPreview sets the
  // application/x-media-id payload (read by the chat/tool/picker drop zones)
  // and a compact drag image, all synchronously within the dragstart gesture.
  const thumbnailUrl = getThumbnailUrl(currentItem.value.file_hash, 128)
  const fileFormat = currentItem.value.file_format || ''
  const itemIsVideo = ['mp4', 'webm', 'mov', 'avi', 'mkv', 'ogg'].includes(fileFormat.toLowerCase())
  createDragPreview(event, thumbnailUrl, currentPayloadId.value, fileFormat, itemIsVideo)
  if (currentAssetId.value) {
    event.dataTransfer?.setData('application/x-stimma-assets', JSON.stringify({
      items: [{
        asset_id: currentAssetId.value,
        revision_id: currentItem.value.revision_id ?? null,
        media_id: currentPayloadId.value,
      }],
    }))
  }
}

// Drag handle on the control strip: an explicit "drag the file out" affordance
// so users don't have to know the ⌥ modifier. Always exports (native Tauri
// drag) — that's the whole point of the handle.
async function handleExportDragStart(event) {
  if (!currentItem.value || !currentItem.value.file_path) return
  await desktopDragStart(event, currentPayloadId.value, currentItem.value.file_path)
}

// === Auto-advance engine (generate-forever) ================================
// See the design note at the FOLLOW_MIN_DWELL_MS declaration. In short: arrivals
// only PIN the current image; a dwell-gated stepper walks currentIndex back toward
// 0 (newest), one image per >=1.5s window (videos wait for their natural end).

// A new item lands somewhere in provider order, shifting items at/after that
// index +1. Keep the currently displayed item steady when the insert is before it.
// In follow mode, an insert before/on the current item becomes lag++ (the stepper
// will catch up); inserts behind the current item do not pull the viewer backward.
function pinForArrival(insertIndex = 0) {
  if (!Number.isFinite(insertIndex) || insertIndex < 0) return
  invalidatePageProviderLoads()
  const oldCache = itemsCache.value
  const newCache = new Map()
  for (const [oldIndex, item] of oldCache) {
    newCache.set(oldIndex >= insertIndex ? oldIndex + 1 : oldIndex, item)
  }
  itemsCache.value = newCache
  if (currentIndex.value >= insertIndex) {
    currentIndex.value++
  }
  if (displayIndex.value != null && displayIndex.value >= insertIndex) displayIndex.value++
}

function getLiveItemKey(item) {
  if (!item) return null
  return item._slideshowItemKey ?? item.id ?? null
}

function clearLiveAdvanceQueue() {
  if (liveAdvanceQueue.value.length > 0) {
    liveAdvanceQueue.value = []
  }
  liveAdvanceEpoch++
}

function enqueueLiveAdvances(candidates) {
  const ordered = orderLiveAdvanceCandidates(candidates)
  if (ordered.length === 0) return
  liveAdvanceQueue.value = [
    ...liveAdvanceQueue.value,
    ...ordered.map(candidate => candidate.key)
  ]
}

function liveIndexForKey(key) {
  return Array.isArray(props.liveItemIds) ? props.liveItemIds.indexOf(key) : -1
}

function dropLiveQueueHead(key) {
  if (liveAdvanceQueue.value[0] !== key) return
  liveAdvanceQueue.value = liveAdvanceQueue.value.slice(1)
}

function dropLiveQueueKey(key) {
  if (key == null || liveAdvanceQueue.value.length === 0) return
  const nextQueue = liveAdvanceQueue.value.filter(candidateKey => candidateKey !== key)
  if (nextQueue.length === liveAdvanceQueue.value.length) return
  liveAdvanceQueue.value = nextQueue
  liveAdvanceEpoch++
}

function sortLiveAdvanceQueue() {
  const oldHead = liveAdvanceQueue.value[0]
  const ordered = orderLiveAdvanceKeys(liveAdvanceQueue.value, props.liveItemIds)
  liveAdvanceQueue.value = ordered
  if (ordered[0] !== oldHead) {
    liveAdvanceEpoch++
  }
}

function clearProviderCacheSlot(actualIndex) {
  const pageSize = 50
  loadingPages.value.delete(Math.floor(actualIndex / pageSize))
  itemsCache.value.delete(actualIndex)
}

async function refreshLiveItemForKey(key) {
  const targetDisplayIndex = liveIndexForKey(key)
  if (targetDisplayIndex < 0) return null

  const actualIndex = getActualIndex(targetDisplayIndex)
  clearProviderCacheSlot(actualIndex)
  await ensureItemLoaded(actualIndex)

  const item = itemsCache.value.get(actualIndex) || null
  if (getLiveItemKey(item) === key) {
    return { index: targetDisplayIndex, actualIndex, item }
  }
  return null
}

// Arrival entry point: diff successive provider-order id lists and pin each
// inserted item at the index it actually landed. Watching the list (rather than
// the completion WS event) keeps pins exactly 1:1 with provider inserts: the
// jobs manager prefetches media before exposing a completed job, so at WS time
// the job is not in the list yet and an index lookup would drop every arrival.
// This also naturally covers post-processing chains (the job enters the list
// only when its final image is ready) and out-of-order completions.
watch(() => props.liveItemIds, (newIds, oldIds) => {
  if (!Array.isArray(newIds) || !Array.isArray(oldIds)) return
  if (!props.autoAdvanceOnNew) {
    if (newIds.length === oldIds.length && newIds.every((id, i) => id === oldIds[i])) return
    const next = reconcileSlideshowCollection(oldIds, newIds, itemsCache.value, currentIndex.value)
    invalidatePageProviderLoads()
    localRemovedIds.value = new Set()
    itemsCache.value = next.cache
    localTotalCount.value = newIds.length
    // A removed selection requires real navigation. An insertion only moves
    // its index; the display lock preserves the image, zoom and nested view.
    if (next.removed) isUserNavigating.value = true
    currentIndex.value = next.index
    if (!newIds.length) { close(); return }
    ensureItemLoaded(next.index)
    preloadNearbyItems(next.index)
    return
  }
  const arrivals = diffInsertedLiveIds(newIds, oldIds)
  if (arrivals.length === 0) {
    sortLiveAdvanceQueue()
    scheduleAdvance()
    return
  }
  // Ascending index order: pinForArrival works in final-list coordinates once
  // every earlier (newer) insert has been applied, so applying top-down after a
  // multi-insert flush shifts the cache exactly once per inserted item.
  const queueCandidates = []
  let pinned = 0
  for (const arrival of arrivals) {
    const shouldQueue = shouldQueueLiveArrival({
      currentIndex: currentIndex.value,
      insertIndex: arrival.index,
      followStream: followStream.value,
      randomized: isRandomized.value
    })
    pinForArrival(arrival.index)
    if (shouldQueue) queueCandidates.push(arrival)
    pinned++
  }
  if (!pinned) return
  enqueueLiveAdvances(queueCandidates)
  sortLiveAdvanceQueue()
  console.log(`[SlideshowDebug] live_inserts count=${pinned} queued=${queueCandidates.length} followStream=${followStream.value} currentIndex=${currentIndex.value}`)
  // Every visible arrival pins when it lands before/on the current item (never swaps
  // the screen). The stepper catches up if we follow.
  scheduleAdvance()
})

// --- scheduling -------------------------------------------------------------

// Is the follow-catch-up stepper the active advance source right now? Disabled in
// sub-views and under shuffle (where "newest" is meaningless). Takes precedence
// over the manual Play timer while live arrivals are queued.
function followActiveNow() {
  return props.autoAdvanceOnNew && followStream.value && !isRandomized.value && liveAdvanceQueue.value.length > 0
}

// Is the manual Play timer the active advance source right now? Inside a set,
// Play steps through the set's members instead of the outer list.
function playActiveNow() {
  if (!isPlaying.value) return false
  if (isViewingSet.value) {
    const count = currentSetView.value?.items.length || 0
    return count > 1 && (setViewIndex.value < count - 1 || loopEnabled.value)
  }
  return currentIndex.value < localTotalCount.value - 1 || loopEnabled.value
}

// Grid cells and source/version views are inspection detours: nothing advances
// while they are open. A set is a sequence, so Play (never live follow) runs there.
function advanceBlockedBySubView() {
  return isViewingGrid.value || isViewingSource.value
}

// Re-validate at fire time — conditions may have changed during a dwell wait, an
// async preload, or a video playthrough (user navigated, entered a sub-view, etc).
function shouldStillAdvance(action) {
  if (!slideshowViewActive || !mobileAdvanceReady.value) return false
  if (advanceBlockedBySubView()) return false
  if (action === performFollowStep) return !isViewingSet.value && followActiveNow()
  if (action === performPlayNext) return playActiveNow()
  return false
}

// Central scheduler. Idempotent: always clears prior arming, then arms the correct
// trigger for the current item (a dwell timer for images, the video's natural end
// for videos). Called after every shown item, every arrival, and on play/follow
// state changes.
function scheduleAdvance() {
  if (dwellTimer) { clearTimeout(dwellTimer); dwellTimer = null }
  videoAdvanceArmed.value = false
  if (!slideshowViewActive || !mobileAdvanceReady.value) return

  // Live arrivals still pin underneath any sub-view, but never pull the user out
  // of one; only an explicit Play advances inside a set.
  if (advanceBlockedBySubView()) return

  let action = null
  let floorMs = 0
  if (!isViewingSet.value && followActiveNow()) {
    action = performFollowStep
    floorMs = FOLLOW_MIN_DWELL_MS
  } else if (playActiveNow()) {
    action = performPlayNext
    floorMs = currentDuration.value * 1000
  } else {
    return
  }

  const elapsed = slideshowDwell.elapsed()
  const remaining = Math.max(0, floorMs - elapsed)

  if (isVideo.value && !production.live.value) {
    // Video: advance at the next logical MSE loop boundary, but never before the
    // floor. Below the floor the continuous timeline keeps looping in place.
    if (remaining <= 0) {
      videoAdvanceArmed.value = true
      ensureVideoPlaying()
    } else {
      dwellTimer = setTimeout(() => {
        dwellTimer = null
        if (shouldStillAdvance(action)) { videoAdvanceArmed.value = true; ensureVideoPlaying() }
      }, remaining)
    }
  } else {
    // Image / audio / other: advance once the floor elapses.
    dwellTimer = setTimeout(() => {
      dwellTimer = null
      if (shouldStillAdvance(action)) action()
    }, remaining)
  }
}

// An armed video must be playing to reach the next logical MSE boundary.
function ensureVideoPlaying() {
  if (!mobileAutoplayAllowed.value) return
  const el = videoElement.value
  if (!el) return
  try {
    if (el.ended) el.currentTime = 0
    if (el.paused) void el.play()
  } catch (e) { /* ignore */ }
}

// Fired by the MSE controller at a logical loop boundary while armed. Perform the
// queued advance if it is still valid; otherwise continue looping and re-arm.
function onVideoEnded() {
  if (!mobileAutoplayAllowed.value || !mobileAdvanceReady.value) return
  videoAdvanceArmed.value = false
  if (shouldStillAdvance(performFollowStep)) {
    performFollowStep()
  } else if (shouldStillAdvance(performPlayNext)) {
    performPlayNext()
  } else {
    const el = videoElement.value
    if (el) {
      try {
        if (!msePlayback) el.currentTime = 0
        void el.play()
      } catch (e) { /* ignore */ }
    }
    scheduleAdvance()
  }
}

function handleNativeVideoError() {
  if (!msePlayback) mediaLoaded.value = true
}

// Native fallback has real media ends instead of MSE logical boundaries.
// Keep looping while no slideshow advance is armed; once armed, the same end
// becomes the handoff point to the next item.
function handleNativeVideoEnded() {
  if (!mobileAutoplayAllowed.value || !mobileAdvanceReady.value) return
  if (msePlayback) return
  if (videoAdvanceArmed.value) {
    onVideoEnded()
    return
  }
  const el = videoElement.value
  if (!el) return
  el.currentTime = 0
  void el.play().catch(() => {})
}

// --- advance actions --------------------------------------------------------

// Push cached metadata for `item` into the info-panel refs (extracted from the old
// atomic transition).
function applyMetadataFromCache(item) {
  const metadata = metadataCache.value.get(metadataCacheKey(item))
  if (!metadata) return
  faces.value = metadata.faces
  mediaProjects.value = metadata.projects || []
  mediaCollections.value = metadata.collections
  generationJob.value = metadata.job
  chatInfo.value = metadata.chat
  descendants.value = metadata.descendants || []
  inspiredDescendants.value = metadata.inspiredDescendants || []
}

// Follow-catch-up step: drain one queued live arrival, preloading first to avoid
// flicker, then swapping atomically. The queue stores stable provider item keys
// (ToolView job ids), so arrivals during awaits can shift indexes without changing
// the target media. Aborts without swapping if the user navigated away mid-preload.
async function performFollowStep() {
  if (stepInFlight) return
  if (!shouldStillAdvance(performFollowStep)) return
  const targetKey = liveAdvanceQueue.value[0]
  if (targetKey == null) return

  stepInFlight = true
  isAtomicTransition.value = true
  const stepEpoch = liveAdvanceEpoch
  let swapped = false
  try {
    let resolved = await refreshLiveItemForKey(targetKey)
    let targetDisplayIndex = resolved?.index ?? -1
    let actualIndex = resolved?.actualIndex ?? -1
    let target = resolved?.item || null
    if (targetDisplayIndex < 0) {
      dropLiveQueueHead(targetKey)
      return
    }

    // Brief retry if the file isn't ingested yet (rare; it usually arrived >=1.5s ago).
    let retries = 0
    while ((!target || (!target.file_hash && !target._placeholder)) && retries < 3) {
      await new Promise(r => setTimeout(r, 300))
      resolved = await refreshLiveItemForKey(targetKey)
      targetDisplayIndex = resolved?.index ?? -1
      actualIndex = resolved?.actualIndex ?? -1
      target = resolved?.item || null
      if (targetDisplayIndex < 0) break
      retries++
    }

    if (!target || (!target.file_hash && !target._placeholder)) {
      console.warn(`[SlideshowDebug] follow_step_target_not_ready key=${targetKey} actualIndex=${actualIndex} id=${target?.id}`)
      return // re-armed in finally
    }

    // Preload image file (for images) + metadata. Videos stream via the element.
    const preloads = [fetchAndCacheMetadata(target).catch(() => null)]
    // The awaits above may outlive the view or this follow step.
    if (target.file_hash && !isVideoType(target) && slideshowViewActive && stepEpoch === liveAdvanceEpoch) {
      // Decoded into the slideshow cache, so the hero shows `screen` at once.
      preloads.push(Promise.race([preloadAndDecodeImage(getImageTierUrl(target, 'screen'), { heavy: tierServesOriginal(target, 'screen') }), new Promise(resolve => setTimeout(resolve, 5000))]))
    }
    await Promise.all(preloads)

    // Re-validate AFTER the awaits: never yank a user who navigated away (issue 1b).
    if (
      stepEpoch !== liveAdvanceEpoch ||
      liveAdvanceQueue.value[0] !== targetKey ||
      !shouldStillAdvance(performFollowStep)
    ) {
      console.log('[SlideshowDebug] follow_step_aborted no_longer_following')
      return
    }

    // ---- synchronous swap section (no awaits) ----
    targetDisplayIndex = liveIndexForKey(targetKey)
    if (targetDisplayIndex < 0) {
      dropLiveQueueHead(targetKey)
      return
    }
    const currentActualIndex = getActualIndex(targetDisplayIndex)
    const cachedAtCurrentSlot = itemsCache.value.get(currentActualIndex)
    const swapItem = getLiveItemKey(cachedAtCurrentSlot) === targetKey ? cachedAtCurrentSlot : target
    mediaLoaded.value = false
    currentIndex.value = targetDisplayIndex
    displayItem.value = swapItem
    // Keep the drift tracker in sync so the baseCurrentItem watcher doesn't fight us.
    const identity = itemIdentity(swapItem)
    currentMediaId.value = identity
    emit('update:currentMediaId', identity)
    dropLiveQueueHead(targetKey)
    applyMetadataFromCache(swapItem)
    visibleFaceOverlays.value.clear()
    if (swapItem.file_hash) preloadDragPreview(getThumbnailUrl(swapItem.file_hash, 128))
    swapped = true
    console.log(`[SlideshowDebug] follow_step_swap index=${targetDisplayIndex} id=${swapItem.id} queuedRemaining=${liveAdvanceQueue.value.length}`)
    if (stripScrollerRef.value?.refresh) void stripScrollerRef.value.refresh()
  } finally {
    isAtomicTransition.value = false
    stepInFlight = false
    // On a swap, the displayItem identity watch stamps the dwell start and re-arms.
    // On an abort/give-up (no swap), re-arm here so we retry on the next tick.
    if (!swapped) scheduleAdvance()
  }
}

// Manual Play timer step: walk toward older items (wraps with loopEnabled).
function performPlayNext() {
  if (!shouldStillAdvance(performPlayNext)) return
  next()
  // Re-arm with a fresh dwell. For an item change the displayItem watch also re-arms
  // (idempotent); for a no-op (e.g. single-item loop) this avoids a busy loop.
  slideshowDwell.shown()
  scheduleAdvance()
}

// Lifecycle
watch(mobileAdvanceReady, ready => {
  if (ready) slideshowDwell.resume()
  else slideshowDwell.pause()
  scheduleAdvance()
}, { immediate: true, flush: 'sync' })

watch(mobileForeground, foreground => {
  if (foreground) return
  slideshowSwipe.cancel()
  resetGalleryDrag()
  if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null }
  if (isVideo.value && videoElement.value) {
    deactivatedVideoState = {
      fileHash: displayItem.value?.file_hash,
      logicalTime: msePlayback?.logicalCurrentTime ?? videoElement.value.currentTime ?? 0,
    }
    resumeVideoPending = true
  }
  // An image presentation resumes its remaining dwell. Media waits for Play;
  // neither the manual timer nor follow mode may restart sound on wake.
  if (isVideo.value || isAudio.value) {
    isPlaying.value = false
    followStream.value = false
  }
}, { flush: 'sync' })

function updateKeepAwake() {
  void updateNativeKeepAwake(slideshowViewActive && mobileAdvanceReady.value && (isPlaying.value || (isVideo.value && !videoPaused.value)))
  if (!isMobileShell()) setScreenWakeLock(slideshowViewActive)
}
watch([isPlaying, isVideo, videoPaused, mobileAdvanceReady], updateKeepAwake)

function recoverVideoAfterResume() {
  if (!resumeVideoPending || !slideshowViewActive || !mobileForeground.value) return
  resumeVideoPending = false
  refreshKey.value++
}

watch(() => displayItem.value?.file_hash, () => {
  imageLoadFailed.value = false
  imageRecoveryRevision.value = 0
})

// Global keyboard shortcuts for slideshow
useGlobalKeyboardShortcuts({
  onKeydown: handleKeydown
})

// media_deleted/media_bulk_deleted carry payload ids (media_id namespace),
// while deletingItemIds/localRemovedIds/mediaList are keyed by browser
// identity (itemIdentity → asset id). The two id sequences are independent,
// so a raw media_id must never enter those sets: resolve each payload id to a
// visible item first. Unresolved ids (e.g. historical revision payloads) are
// a no-op, not a removal.
function browserIdentitiesForPayloadIds(mediaIds) {
  const wanted = new Set(mediaIds)
  const source = props.mediaList ? mediaListCache() : itemsCache.value
  const identities = []
  for (const item of source.values()) {
    if (item && wanted.has(itemPayloadId(item))) {
      const identity = itemIdentity(item)
      if (identity != null) identities.push(identity)
    }
  }
  return identities
}

// WebSocket handler: media_deleted (external deletion)
function handleMediaDeletedWs(data) {
  const mediaIds = data?.media_ids || (data?.media_id ? [data.media_id] : [])
  if (!mediaIds.length) return
  const payloadIds = new Set(mediaIds)

  const externalIds = browserIdentitiesForPayloadIds(mediaIds)
    .filter(id => !deletingItemIds.value.has(id) && !localRemovedIds.value.has(id))
  if (externalIds.length === 0) {
    // Still purge any metadata/decoded/source-stack caches for deleted payloads
    removeMediaIdsFromCache(new Set(), payloadIds)
    return
  }
  const removedIds = new Set(externalIds)

  // External deletion - mark as removed and advance
  localRemovedIds.value = new Set([...localRemovedIds.value, ...externalIds])

  // Update shared mediaList so grid sees the removal
  if (props.mediaList) {
    props.mediaList.removeItems(externalIds)
  }

  applyRemovalToCount(externalIds.length)
  handleRemovedMediaIdsLocally(removedIds, payloadIds)
}

// WebSocket handler: media_bulk_deleted
function handleMediaBulkDeletedWs(data) {
  const { media_ids } = data || {}
  if (!media_ids?.length) return
  const payloadIds = new Set(media_ids)

  const externalIds = browserIdentitiesForPayloadIds(media_ids)
    .filter(id => !deletingItemIds.value.has(id) && !localRemovedIds.value.has(id))
  if (externalIds.length === 0) {
    removeMediaIdsFromCache(new Set(), payloadIds)
    return
  }

  localRemovedIds.value = new Set([...localRemovedIds.value, ...externalIds])

  if (props.mediaList) {
    props.mediaList.removeItems(externalIds)
  }

  const idsToRemove = new Set(externalIds)

  applyRemovalToCount(externalIds.length)
  handleRemovedMediaIdsLocally(idsToRemove, payloadIds)
}

function handleAssetsRemovedWs(data) {
  if (data.profile_id && data.profile_id !== getCurrentProfileId()) return
  const ids = data.asset_ids || [data.asset_id || data.asset?.id].filter(Boolean)
  const payloadIds = new Set(data.media_ids || (data.media_id ? [data.media_id] : []))
  // Trashed or deleted elsewhere: a set member leaves, a grid cell empties.
  const members = props.isTrashView ? new Set() : pruneContainerViewsForAssets(ids)
  // An item already removed here was counted once; a later event for it (the
  // permanent-deletion queue purging an asset this view trashed) is not a
  // second removal.
  let externalIds = ids.filter((id) => !deletingItemIds.value.has(id) && !localRemovedIds.value.has(id))
  // A set or grid member is usually not in the list behind the container (a
  // list of sets, say); it counts against that list only when the list holds it.
  if (props.mediaList) {
    externalIds = externalIds.filter(id => (
      !(members.has(id) || containerMemberRemovals.has(id)) || props.mediaList.findIndex?.(id) >= 0
    ))
  }
  if (externalIds.length === 0) {
    removeMediaIdsFromCache(new Set(ids), payloadIds)
    return
  }
  localRemovedIds.value = new Set([...localRemovedIds.value, ...externalIds])
  if (props.mediaList) props.mediaList.removeItems(externalIds)
  applyRemovalToCount(externalIds.length)
  handleRemovedMediaIdsLocally(new Set(externalIds), payloadIds)
}

function handleAssetsRestoredWs(data) {
  if (data.profile_id && data.profile_id !== getCurrentProfileId()) return
  if (isViewingSet.value || isViewingGrid.value) void refreshContainerViews()
  // A set or grid overview reads its content once; reload it to refill the slot.
  else if (isSet.value || isGrid.value) refreshKey.value++
}

// WebSocket handler: auto_delete_removed
function handleAutoDeleteRemovedWs(data) {
  const { media_id } = data
  if (media_id) {
    applyMediaPatchToLocalState(media_id, { expires_at: null })
  }
}

// WebSocket handler: media_updated (update info panel in real-time)
function handleMediaUpdatedWs(data) {
  const { media_id, fields, media } = data
  if (!media_id || !media) return
  const updateFields = Array.isArray(fields) ? fields : []

  applyMediaPatchToLocalState(media_id, mediaUpdatePatch(updateFields, media))

  // Force re-render of marker UI if markers changed
  if (updateFields.includes('markers')) {
    markerUpdateTrigger.value++
  }
}

onMounted(async () => {
  // Own keyboard focus while open. Handle Escape on this surface before older
  // window listeners can interpret the same keypress as navigation.
  overlay.value?.focus({ preventScroll: true })
  stopImageRecovery = subscribeImageRecovery({
    element: () => mediaContainerRef.value,
    failed: () => imageLoadFailed.value,
    retry: () => { imageLoadFailed.value = false; imageRecoveryRevision.value++ },
  })
  window.addEventListener('stimma:media-reconnected', recoverVideoAfterResume)
  // Reset any stale loading states from previous mount
  setViewLoading.value = false

  // Subscribe to WebSocket events FIRST - before any awaits that could fail
  // and prevent registration. Store unsubscribe functions for cleanup.
  // (Generate-forever arrivals are driven by the liveItemIds watcher, not a WS
  // event — the provider list is the source of truth for insert positions.)
  wsUnsubscribers.push(onWebSocketEvent('media_deleted', handleMediaDeletedWs))
  wsUnsubscribers.push(onWebSocketEvent('media_permanently_deleted', handleMediaDeletedWs))
  wsUnsubscribers.push(onWebSocketEvent('media_bulk_deleted', handleMediaBulkDeletedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_deleted', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_trashed', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('assets_trashed', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_identity_deleted', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_identities_deleted', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_permanently_deleted', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('assets_permanently_deleted', handleAssetsRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('asset_current_revision_changed', handleAssetCurrentRevisionChanged))
  if (props.isTrashView) {
    wsUnsubscribers.push(onWebSocketEvent('asset_restored', handleAssetsRemovedWs))
    wsUnsubscribers.push(onWebSocketEvent('assets_restored', handleAssetsRemovedWs))
  } else {
    // A restored member comes back into its slot in an open set or grid.
    wsUnsubscribers.push(onWebSocketEvent('asset_restored', handleAssetsRestoredWs))
    wsUnsubscribers.push(onWebSocketEvent('assets_restored', handleAssetsRestoredWs))
  }

  // Ensure tools cache is populated for displaying tool names in history
  fetchProvidersAndTools()

  // Set initial body class if focus mode is enabled
  if (focusMode.value) {
    document.body.classList.add('slideshow-focus-mode')
  }

  // Set up mouse move listener for idle cursor hiding. Listen on
  // window (not just the overlay) so moving the mouse over a modal/popup that
  // floats above the slideshow also reveals the cursor.
  window.addEventListener('mousemove', handleMouseMove)
  if (overlay.value) {
    resetCursorTimeout()
  }
  if (!isMobileShell()) setScreenWakeLock(true)

  // Initialize shuffled indices if randomized from URL
  if (props.randomized && props.randomSeed) {
    isRandomized.value = true
    shuffledIndices.value = createShuffledIndices(localTotalCount.value, props.randomSeed)
  }

  // Skip pageProvider loading if items are provided directly (nested slideshow)
  if (!props.items) {
    // Load initial item and nearby items
    const actualIndex = getActualIndex(currentIndex.value)
    await ensureItemLoaded(actualIndex)

    // Verify the item was actually loaded - if not, try index 0 as fallback
    // Check the appropriate cache based on whether we're using shared mediaList
    const itemFromCache = props.mediaList
      ? props.mediaList.getItem(actualIndex)
      : itemsCache.value.get(actualIndex)

    console.log('[SlideshowMode] After ensureItemLoaded:', {
      actualIndex,
      startIndex: props.startIndex,
      currentIndex: currentIndex.value,
      hasMediaList: !!props.mediaList,
      itemFromCache: itemFromCache?.id,
      itemFromCacheHash: itemFromCache?.file_hash?.substring(0, 8),
      mediaListTotal: props.mediaList?.totalCount?.value
    })

    if (!itemFromCache) {
      console.warn(`Slideshow: Item at index ${actualIndex} not found after loading, trying index 0`)
      if (actualIndex !== 0) {
        await ensureItemLoaded(0)
        const hasItemAtZero = props.mediaList
          ? props.mediaList.getItem(0)
          : itemsCache.value.has(0)
        if (hasItemAtZero) {
          currentIndex.value = 0
        }
      }
    }

    preloadNearbyItems(currentIndex.value)
  }

  // Initialize the advance engine: stamp the initial dwell and arm the scheduler
  // (the displayItem identity watch will re-stamp/re-arm once the first item loads).
  slideshowDwell.shown()
  scheduleAdvance()

  // Fetch available markers
  await fetchMarkers()

  // Listen for markers config changes
  window.addEventListener('markers-changed', fetchMarkers)

  // Close volume popup on click outside

  // NOTE: WebSocket handlers were registered at the top of onMounted (before awaits)
  // Register remaining WS handlers that are less critical (OK if they miss initial events)
  wsUnsubscribers.push(onWebSocketEvent('auto_delete_removed', handleAutoDeleteRemovedWs))
  wsUnsubscribers.push(onWebSocketEvent('media_updated', handleMediaUpdatedWs))
})

onUnmounted(() => {
  window.removeEventListener(VERSION_SPLIT_EVENT, handleVersionSplit)
  resetGalleryDrag()
  stopImageRecovery?.()
  window.removeEventListener('stimma:media-reconnected', recoverVideoAfterResume)
  void updateNativeKeepAwake(false)
  setScreenWakeLock(false)
  if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null }
  cancelMediaPreloads()
  // Late preloads (live follow, neighbors) check this before starting.
  slideshowViewActive = false
  warmedVideoCache.clear()
  destroyMsePlayback()
  if (releaseHeroLoad) {
    releaseHeroLoad()
    releaseHeroLoad = null
  }
  // Clean up WebSocket handlers to prevent leaked handlers from accumulating
  for (const unsub of wsUnsubscribers) {
    unsub()
  }
  wsUnsubscribers.length = 0

  stopSlideshowTimer()
  // Clean up focus mode body class
  document.body.classList.remove('slideshow-focus-mode')
  // Clean up cursor hiding
  window.removeEventListener('mousemove', handleMouseMove)
  cleanupCursorTimeout()
  // Clean up ResizeObserver
  if (containerResizeObserver) {
    containerResizeObserver.disconnect()
    containerResizeObserver = null
  }
  // Clean up markers-changed listener
  window.removeEventListener('markers-changed', fetchMarkers)
  // Clean up volume popup click-outside listener
})

// Also clean up focus mode when deactivated by KeepAlive (e.g., navigating away)
// This is needed because the parent view uses KeepAlive, so onUnmounted won't fire
onDeactivated(() => {
  if (slideshowCompact.value) showSidebar.value = false
  compactMoreOpen.value = false
  resetGalleryDrag()
  cancelMediaPreloads()
  slideshowViewActive = false
  slideshowDwell.pause()
  stopSlideshowTimer()
  void updateNativeKeepAwake(false)
  setScreenWakeLock(false)
  document.body.classList.remove('slideshow-focus-mode')
  cleanupCursorTimeout()
  // WebKit can return a KeepAlive-cached MSE video with a dead compositor
  // surface after sidebar navigation. Release the hidden MediaSource now; the
  // activation path remounts the element and rebuilds it while preserving the
  // logical playhead and the rest of the slideshow state.
  if (isVideo.value && videoElement.value) {
    deactivatedVideoState = {
      fileHash: displayItem.value?.file_hash,
      logicalTime: msePlayback?.logicalCurrentTime ?? videoElement.value.currentTime ?? 0,
    }
    destroyMsePlayback()
  }
  // Hidden by KeepAlive — a pending hero load must not keep throttling
  // thumbnails elsewhere in the app.
  if (releaseHeroLoad) {
    releaseHeroLoad()
    releaseHeroLoad = null
  }
})

// Rebuild a video element after KeepAlive activation. Reusing WebKit's old
// composited media layer is what leaves the hero black even though the strip
// and slideshow state are still present.
onActivated(() => {
  slideshowViewActive = true
  if (mobileAdvanceReady.value) slideshowDwell.resume()
  updateKeepAwake()
  resetCursorTimeout()
  scheduleAdvance()
  if (isVideo.value && deactivatedVideoState) {
    refreshKey.value++
  } else {
    deactivatedVideoState = null
  }
  if (!props.items) {
    const actualIndex = getActualIndex(currentIndex.value)
    const missing = props.mediaList
      ? !props.mediaList.getItem(actualIndex)
      : !itemsCache.value.has(actualIndex)
    if (missing) {
      void ensureItemLoaded(actualIndex)
        .then(() => { if (slideshowViewActive) preloadNearbyItems(currentIndex.value) })
        .catch(() => {})
    }
  }
  if (mediaLoaded.value) void preloadNearbyMedia(currentIndex.value)
})

// Set up ResizeObserver when container ref becomes available
watch(mediaContainerRef, (newRef, oldRef) => {
  // Clean up old observer
  if (containerResizeObserver) {
    containerResizeObserver.disconnect()
    containerResizeObserver = null
  }
  // Set up new observer
  if (newRef) {
    containerResizeObserver = new ResizeObserver((entries) => {
      for (const entry of entries) {
        containerSize.value = {
          width: entry.contentRect.width,
          height: entry.contentRect.height
        }
      }
    })
    containerResizeObserver.observe(newRef)
  }
}, { immediate: true })

// Watch for item changes
watch(currentIndex, async (newIndex) => {
  // Abort speculative preloads from the previous slide immediately so the new
  // slide owns the connection pool and backend workers.
  cancelMediaPreloads()
  // Load current and nearby items (preloadNearbyItems handles actual index mapping)
  const actualIndex = getActualIndex(newIndex)
  await ensureItemLoaded(actualIndex)

  // If item still not in cache after loading, the index might be invalid
  // This can happen if totalCount is stale or items were deleted
  if (!itemsCache.value.has(actualIndex) && !props.items) {
    console.warn(`Slideshow: Navigation to index ${actualIndex} failed - item not in page results`)
    // Clamp to valid range if possible
    if (localTotalCount.value > 0 && newIndex >= localTotalCount.value) {
      currentIndex.value = localTotalCount.value - 1
    }
  }

  preloadNearbyItems(newIndex)
})

// Do not let speculative full-resolution transfers compete with the current
// hero. Once it is decoded and paintable, spend a small parallel budget on
// the most likely next images.
watch(mediaLoaded, (loaded) => {
  if (loaded && galleryHandoff.value) resetGalleryDrag()
  if (loaded && !isViewingGrid.value && !isViewingSource.value) {
    void preloadNearbyMedia(currentIndex.value)
  }
})

// Face data is now loaded in the consolidated metadata watcher below

// Parse landmarks JSON string into array of {x, y} points
function parseLandmarks(landmarksStr) {
  if (!landmarksStr) return []
  try {
    const parsed = JSON.parse(landmarksStr)
    // Backend stores landmarks as array of {x, y} objects (normalized 0-1)
    if (Array.isArray(parsed)) {
      // If it's already an array of {x, y} objects
      if (parsed[0] && typeof parsed[0] === 'object' && 'x' in parsed[0] && 'y' in parsed[0]) {
        return parsed
      }
      // If it's an array of arrays [[x1, y1], [x2, y2], ...]
      if (Array.isArray(parsed[0])) {
        return parsed.map(p => ({ x: p[0], y: p[1] }))
      }
      // If it's a flat array [x1, y1, x2, y2, ...]
      if (typeof parsed[0] === 'number') {
        const points = []
        for (let i = 0; i < parsed.length; i += 2) {
          points.push({ x: parsed[i], y: parsed[i + 1] })
        }
        return points
      }
    }
    return []
  } catch (e) {
    console.error('Failed to parse landmarks:', e)
    return []
  }
}

// Handle media load event - show checkerboard for transparency only after loaded.
// For <img>, the native `load` event fires once bytes are downloaded but before
// the browser finishes decoding the bitmap (async decoding by default), leaving
// a brief window where nothing is painted and the checker background shows
// through underneath. Wait for decode() so the flip to checker lines up with
// pixels actually landing on screen. Rapid nav guard: bail if the user has
// already moved on to a different item by the time decode() settles.
function handleMediaLoad(event) {
  imageLoadFailed.value = false
  if (event?.target && event.target === videoElement.value && !msePlayback && deactivatedVideoState?.fileHash === displayItem.value?.file_hash) {
    event.target.currentTime = deactivatedVideoState.logicalTime
    deactivatedVideoState = null
  }
  const img = event?.target
  const itemId = itemIdentity(displayItem.value)
  const finish = () => {
    if (itemIdentity(displayItem.value) !== itemId) return
    mediaLoaded.value = true
    // Apply saved volume to newly loaded video
    if (videoElement.value) {
      videoElement.value.volume = volume.value
    }
  }
  if (img?.tagName === 'IMG' && typeof img.decode === 'function') {
    img.decode().then(finish, finish)
  } else {
    finish()
  }
}

// Handle context menu on main image or thumbnails
// Every media kind answers a right-click with the item's menu: overviews,
// documents, players and pages, not just pictures. Controls and fields keep
// the browser's menu (viewer control rows stop it themselves), and so does
// selected text, so it can still be copied.
const STAGE_MENU_EXEMPT = 'button,a,input,textarea,select,summary,[contenteditable]:not([contenteditable="false"]),[role="slider"],[role="menu"],[role="menuitem"],[role="dialog"]'
function handleStageContextMenu(event) {
  if (event.defaultPrevented || !displayItem.value || displayItem.value._placeholder) return
  if (event.target?.closest?.(STAGE_MENU_EXEMPT)) return
  if (String(window.getSelection?.() || '').trim()) return
  handleContextMenu(event, displayItem.value)
}

function handleContextMenu(event, item) {
  const mediaId = itemPayloadId(item)
  const assetId = hasAssetIdentity(item || {}) ? itemIdentity(item) : null
  if (!mediaId && !assetId) return
  contextMenu.show({
    event,
    mediaId,
    mediaIds: mediaId ? [mediaId] : [],
    assetId,
    assetIds: assetId ? [assetId] : [],
    selectedItems: item ? [item] : [],
    fileHash: item?.file_hash,
    projectId: ownerProjectId.value,
    memberOf: containerMemberMenu(item),
  })
}

function containerMemberMenu(item) {
  const context = containerMemberContext(item)
  if (!context) return null
  if (context.type !== 'set' && context.type !== 'grid') return { type: context.type, embedded: false }
  return {
    type: context.type,
    embedded: context.embedded,
    onDelete: (options) => { void deleteContainerMember(containerMemberContext(item) || context, options) },
    onRemove: context.type === 'set' && !context.embedded ? () => removeFromCurrentSet(item) : undefined,
  }
}

// Watch for randomization changes from parent (URL restore)
watch(() => props.randomized, (newValue) => {
  if (newValue && props.randomSeed && !isRandomized.value) {
    // Parent enabled randomization (e.g., from URL)
    clearLiveAdvanceQueue()
    isRandomized.value = true
    shuffledIndices.value = createShuffledIndices(props.totalCount, props.randomSeed)
  } else if (!newValue && isRandomized.value) {
    // Parent disabled randomization
    clearLiveAdvanceQueue()
    isRandomized.value = false
    shuffledIndices.value = []
  }
})

// Watch loop setting and persist to localStorage
watch(loopEnabled, (newValue) => {
  const settings = loadSettings()
  settings.loopEnabled = newValue
  saveSettings(settings)
})

// Watch duration index and persist to localStorage
watch(currentDurationIndex, (newValue) => {
  const settings = loadSettings()
  settings.durationIndex = newValue
  saveSettings(settings)
})

// Watch for total count changes from parent (happens after websocket refresh)
watch(() => props.totalCount, (newValue, oldValue) => {
  // When server updates count, clear local removed IDs - server state is now correct
  if (oldValue !== undefined && newValue !== oldValue) {
    localRemovedIds.value = new Set()
  }

  localTotalCount.value = newValue

  // pageProvider path: the parent count is authoritative, so close when it genuinely
  // empties (e.g. the last item was deleted). The mediaList path closes via
  // applyRemovalToCount instead. Guard on a real >0 -> 0 transition so we never close
  // on the initial mount.
  if (!props.mediaList && oldValue !== undefined && oldValue > 0 && newValue <= 0) {
    close()
    return
  }

  // Resiliency: pinning happens on the WS event (1:1 with completions), so do NOT
  // pin here — that would double-count. We only re-arm the advance scheduler so the
  // stepper keeps moving even if a single WS completion was missed (the displayItem
  // lock + baseCurrentItem drift-correction keep the on-screen item correct).
  if (props.autoAdvanceOnNew && oldValue !== undefined && newValue > oldValue) {
    console.log(`[SlideshowMode auto-advance] count_delta ${oldValue} -> ${newValue} followStream=${followStream.value}`)
    scheduleAdvance()
  }

  // Rebuild shuffled indices when count changes to keep them in sync
  if (isRandomized.value && shuffledIndices.value.length !== newValue) {
    const seed = props.randomSeed || Date.now()
    shuffledIndices.value = createShuffledIndices(newValue, seed)
  }
})

// Watch for mediaList.effectiveTotal changes (handles prepend/remove operations)
watch(() => props.mediaList ? unref(props.mediaList.effectiveTotal) : undefined, (newValue) => {
  if (newValue !== undefined && newValue !== localTotalCount.value) {
    localTotalCount.value = newValue
    // Rebuild shuffled indices if randomized
    if (isRandomized.value && shuffledIndices.value.length !== newValue) {
      const seed = props.randomSeed || Date.now()
      shuffledIndices.value = createShuffledIndices(newValue, seed)
    }
  }
})


// Watch video transport visibility and persist to localStorage
watch(showVideoTransport, (newValue) => {
  const settings = loadSettings()
  settings.showVideoTransport = newValue
  saveSettings(settings)
})

// Watch image strip visibility and persist to localStorage
watch(showImageStrip, (newValue) => {
  const settings = loadSettings()
  settings.showImageStrip = newValue
  saveSettings(settings)
})

// Watch focus mode and persist to localStorage
watch(focusMode, (newValue) => {
  const settings = loadSettings()
  settings.focusMode = newValue
  saveSettings(settings)

  // Toggle body class to hide app-level sidebar
  if (newValue) {
    document.body.classList.add('slideshow-focus-mode')
    // Start the idle countdown even if focus mode came from a key press.
    if (slideshowViewActive) resetCursorTimeout()
  } else {
    document.body.classList.remove('slideshow-focus-mode')
  }
})

// Pause cursor hiding while context menu is open
watch(() => contextMenu.state.value.visible, (visible) => {
  if (visible) {
    cleanupCursorTimeout()
  } else {
    resetCursorTimeout()
  }
})

// Apply volume to the video element (persistence lives in useMediaPlayback)
watch(volume, (newValue) => {
  if (videoElement.value) {
    videoElement.value.volume = newValue
  }
})

watch(isMuted, (newValue) => {
  if (videoElement.value) {
    videoElement.value.muted = newValue
    if (!newValue) {
      videoElement.value.volume = volume.value
    }
  }
})

// Fetch and cache all metadata for an item (used for preloading in infinity mode)
async function fetchAndCacheMetadata(item) {
  const identity = itemIdentity(item)
  const mediaId = itemPayloadId(item)
  const cacheKey = metadataCacheKey(item)
  const assetId = hasAssetIdentity(item) ? identity : null
  if (!identity || !mediaId || !cacheKey) return null

  // Check cache first
  const cached = metadataCache.value.get(cacheKey)
  if (cached) return cached

  try {
    // Fetch all metadata in parallel
    const [facesResult, collectionsResult, projectsResult, jobResult, chatResult, lineageResult] = await Promise.all([
      getMediaFaces(mediaId).catch(err => {
        console.error('Failed to load faces:', err)
        return { faces: [] }
      }),
      (assetId ? getAssetCollections(assetId) : axios.get(`/api/media/${mediaId}/collections`).then(r => r.data)).catch(err => {
        console.error('Failed to fetch media collections:', err)
        return []
      }),
      (assetId ? getAssetProjects(assetId) : axios.get(`/api/media/${mediaId}/projects`).then(r => r.data)).catch(err => {
        console.error('Failed to fetch media projects:', err)
        return []
      }),
      axios.get(`/api/media/${mediaId}/generation-job`).then(r => r.data).catch(() => null),
      item.chat_item_id
        ? axios.get(`/api/chats/by-item/${item.chat_item_id}`).then(r => r.data).catch(err => {
            if (err.response?.status === 410) return { error: 'deleted' }
            if (err.response?.status === 404) return { error: 'not_found' }
            return null
          })
        : Promise.resolve(null),
      axios.get(`/api/media/${mediaId}/lineage?include_descendants=true`).then(r => r.data).catch(err => {
        console.error('Failed to fetch lineage:', err)
        return { derivatives: [], descendants: [] }
      })
    ])

    // Extract descendants from lineage (combine immediate derivatives + recursive descendants)
    // Preserve relationship_type alongside media data
    // Filter out entries with missing media (can happen with older/incomplete lineage data)
    const allDescendants = [
      ...(lineageResult?.derivatives || []).filter(d => d?.media?.id).map(d => ({ ...d.media, _relationship_type: d.relationship_type || 'derived' })),
      ...(lineageResult?.descendants || []).filter(d => d?.media?.id).map(d => ({ ...d.media, _relationship_type: d.relationship_type || 'derived' }))
    ]
    // Deduplicate by id
    const descendantMap = new Map()
    allDescendants.forEach(d => descendantMap.set(d.id, d))
    const uniqueDescendants = Array.from(descendantMap.values())

    // Split into derived vs inspired
    const derivedDescendants = uniqueDescendants.filter(d => d._relationship_type !== 'inspired')
    const inspiredDescendants = uniqueDescendants.filter(d => d._relationship_type === 'inspired')

    // Store in cache
    const metadata = {
      faces: facesResult?.faces || [],
      collections: collectionsResult || [],
      projects: projectsResult || [],
      job: jobResult,
      chat: chatResult,
      descendants: derivedDescendants,
      inspiredDescendants: inspiredDescendants
    }
    metadataCache.value.set(cacheKey, metadata)

    return metadata
  } catch (err) {
    console.error('Failed to fetch metadata for media', item.id, err)
    // Return safe defaults so the panel still renders with whatever we have
    return {
      faces: [],
      collections: [],
      projects: [],
      job: null,
      chat: null,
      descendants: [],
      inspiredDescendants: []
    }
  }
}

// Load all metadata when current item changes - parallel fetching with caching
// immediate: true ensures metadata loads even when currentItem has a value at mount
// (e.g. when opened from BrowseGridView with a shared mediaList that already has items cached)
watch(currentItem, async (newItem) => {
  // Skip during atomic transitions - we'll set metadata manually
  if (isAtomicTransition.value) return

  // Clear face overlays when item changes
  visibleFaceOverlays.value.clear()

  if (!newItem?.id) {
    faces.value = []
    mediaProjects.value = []
    mediaCollections.value = []
    generationJob.value = null
    chatInfo.value = null
    descendants.value = []
    inspiredDescendants.value = []
    return
  }

  // Check cache first - if cached, update synchronously (no blink)
  const cached = metadataCache.value.get(metadataCacheKey(newItem))
  if (cached) {
    faces.value = cached.faces
    mediaProjects.value = cached.projects || []
    mediaCollections.value = cached.collections
    generationJob.value = cached.job
    chatInfo.value = cached.chat
    descendants.value = cached.descendants || []
    inspiredDescendants.value = cached.inspiredDescendants || []
    return
  }

  // Not cached - fetch asynchronously (normal navigation, not preloaded infinity mode)
  chatInfoLoading.value = true
  const metadata = await fetchAndCacheMetadata(newItem)
  chatInfoLoading.value = false

  // Stable Asset identity is not enough for this guard: its payload can advance
  // while the old revision's faces/lineage requests are still in flight.
  if (metadata && itemPayloadId(currentItem.value) === itemPayloadId(newItem)) {
    faces.value = metadata.faces
    mediaProjects.value = metadata.projects || []
    mediaCollections.value = metadata.collections
    generationJob.value = metadata.job
    chatInfo.value = metadata.chat
    descendants.value = metadata.descendants || []
    inspiredDescendants.value = metadata.inspiredDescendants || []
  }
}, { immediate: true })

// Strip functions removed - now handled by HorizontalVirtualScroller component


// Fetch all available markers
async function fetchMarkers() {
  try {
    const response = await axios.get('/api/markers')
    availableMarkers.value = response.data
  } catch (error) {
    console.error('Failed to fetch markers:', error)
  }
}

// Fetch collections for current media item
async function fetchMediaCollections(mediaId) {
  if (!mediaId) {
    mediaCollections.value = []
    return
  }

  try {
    const response = await axios.get(`/api/media/${mediaId}/collections`)
    mediaCollections.value = response.data
  } catch (error) {
    console.error('Failed to fetch media collections:', error)
    mediaCollections.value = []
  }
}

async function fetchGenerationJob(mediaId) {
  if (!mediaId) {
    generationJob.value = null
    return
  }

  try {
    const response = await axios.get(`/api/media/${mediaId}/generation-job`)
    generationJob.value = response.data
  } catch (error) {
    // Silently fail - not all images have generation jobs
    generationJob.value = null
  }
}

// Fetch chat info for "Jump to Chat" feature
async function fetchChatInfo(chatItemId) {
  if (!chatItemId) {
    chatInfo.value = null
    return
  }

  chatInfoLoading.value = true
  try {
    const response = await axios.get(`/api/chats/by-item/${chatItemId}`)
    chatInfo.value = response.data
  } catch (error) {
    if (error.response?.status === 410) {
      // Chat was deleted
      chatInfo.value = { error: 'deleted' }
    } else if (error.response?.status === 404) {
      // Chat item or chat not found
      chatInfo.value = { error: 'not_found' }
    } else {
      console.error('Failed to fetch chat info:', error)
      chatInfo.value = null
    }
  } finally {
    chatInfoLoading.value = false
  }
}

// Jump to the chat that generated this image
function jumpToChat() {
  if (!chatInfo.value || chatInfo.value.error) return
  router.push(`/chat/${chatInfo.value.id}`)
}

// Check if a marker is active for current media item
function isMarkerActive(markerId) {
  if (!currentItem.value || !currentItem.value.markers) return false
  return currentItem.value.markers.some(m => m.id === markerId)
}

// Toggle marker for current media item
async function toggleMarker(markerId) {
  if (!currentItem.value) return

  const isActive = isMarkerActive(markerId)
  const mediaId = currentPayloadId.value
  const assetId = currentAssetId.value
  const previousMarkers = currentItem.value.markers || []
  // Marking a trashed Asset restores it server-side (marking is curation),
  // so an auto-trashed item can be rescued in one click from Trash.
  const restoring = !isActive && Boolean(assetId) && isCurrentItemTrashed.value
  const itemId = itemIdentity(currentItem.value)
  if (restoring) deletingItemIds.value.add(itemId)

  try {
    let response
    if (assetId && isActive) {
      response = await removeMarkerFromAsset(assetId, markerId)
    } else if (assetId) {
      response = await addMarkerToAsset(assetId, markerId)
    } else if (isActive) {
      // Remove marker
      response = await axios.delete(`/api/media/${mediaId}/markers/${markerId}`)
    } else {
      // Add marker
      response = await axios.post(`/api/media/${mediaId}/markers/${markerId}`)
    }

    // Use markers from toggle response (avoids a separate GET request)
    const updatedMarkers = response?.data?.markers || response?.markers || (
      isActive
        ? previousMarkers.filter((marker) => marker.id !== markerId)
        : [...previousMarkers, availableMarkers.value.find((marker) => marker.id === markerId)].filter(Boolean)
    )

    applyMediaPatchToLocalState(mediaId, {
      markers: updatedMarkers,
      // Adding explicit curation makes the Asset durable. Reflect that
      // immediately instead of leaving the info panel on a stale projection.
      ...(isActive ? {} : { expires_at: null, auto_delete_at: null }),
      ...(restoring ? { deleted_at: null, asset_state: 'active' } : {}),
    })

    // Force re-render of marker UI
    markerUpdateTrigger.value++

    if (restoring) {
      addToast('Restored and marked', 'success')
      if (props.isTrashView) removeRestoredItemLocally(itemId)
    }
  } catch (error) {
    console.error('Failed to toggle marker:', error)
    if (restoring) addToast('Failed to restore and mark item', 'error')
  } finally {
    if (restoring) setTimeout(() => deletingItemIds.value.delete(itemId), 2000)
  }
}

</script>

<style scoped>
/* Focus mode: the floating chrome (direct children of the overlay) fades out
   when idle, leaving only the picture. Fade out slowly, back in quickly. */
.slideshow-chrome-autohide > .z-chrome:not([data-window-drag-region]) {
  transition: opacity 150ms ease, background-color 200ms ease, color 200ms ease, visibility 0s;
}
/* visibility (after the fade) also takes the hidden controls out of the tab order. */
.slideshow-chrome-idle > .z-chrome:not([data-window-drag-region]) {
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transition: opacity 600ms ease, visibility 0s 600ms;
}
/* A docked band over the full-screen picture: the matte, translucent. */
.dock-glass {
  background: color-mix(in srgb, var(--color-slideshow-matt) 78%, transparent);
}
.compact-bar-btn {
  @apply bg-transparent border-none text-content-tertiary cursor-pointer w-11 h-11 shrink-0 p-0 flex items-center justify-center rounded-md transition-colors hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent;
}

/* Sidebar scrollbar styling */
.sidebar-scroll::-webkit-scrollbar {
  width: 8px;
}

.sidebar-scroll::-webkit-scrollbar-track {
  background: transparent;
}

.sidebar-scroll::-webkit-scrollbar-thumb {
  background: rgba(156, 163, 175, 0.3);
  border-radius: 4px;
}

.sidebar-scroll::-webkit-scrollbar-thumb:hover {
  background: rgba(156, 163, 175, 0.5);
}

/* Firefox scrollbar */
.sidebar-scroll {
  scrollbar-width: thin;
  scrollbar-color: rgba(156, 163, 175, 0.3) transparent;
}

/* Slide transition */
.slide-enter-active,
.slide-leave-active {
  transition: transform 0.3s ease;
}

.slide-enter-from {
  transform: translateX(100%);
}

.slide-leave-to {
  transform: translateX(100%);
}

/* Slide up transition for related strip */
.slide-up-enter-active,
.slide-up-leave-active {
  transition: transform 0.3s ease;
}

.slide-up-enter-from {
  transform: translateY(100%);
}

.slide-up-leave-to {
  transform: translateY(100%);
}

/* Marker button SVG styling */
button :deep(svg) {
  display: inline-block;
  color: currentColor;
}

/* JSON syntax highlighting */
.json-highlighted :deep(.json-key) {
  color: #93c5fd; /* blue-300 */
}
.json-highlighted :deep(.json-string) {
  color: #86efac; /* green-300 */
}
.json-highlighted :deep(.json-number) {
  color: #fdba74; /* orange-300 */
}
.json-highlighted :deep(.json-boolean) {
  color: #c4b5fd; /* violet-300 */
}
.json-highlighted :deep(.json-null) {
  color: #f87171; /* red-400 */
}

/* Volume slider (horizontal) */
.volume-slider {
  -webkit-appearance: none;
  appearance: none;
  background: rgba(255, 255, 255, 0.2);
  border-radius: 9999px;
  height: 4px;
}
.volume-slider::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: white;
  cursor: pointer;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3);
}

/* Volume slider (vertical) */
.volume-slider-vertical {
  -webkit-appearance: none;
  writing-mode: vertical-lr;
  direction: rtl;
  appearance: none;
  background: rgba(255, 255, 255, 0.2);
  border-radius: 9999px;
  width: 4px;
}
.volume-slider-vertical::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: white;
  cursor: pointer;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3);
}
</style>
