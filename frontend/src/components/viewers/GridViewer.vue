<template>
  <div
    ref="gridContainerRef"
    class="w-full h-full bg-slideshow-matt flex flex-col overflow-hidden outline-none"
    tabindex="0"
    @keydown="handleKeydown"
  >
    <!-- Only a grid with labels has toggles. -->
    <GridToggles
      v-if="groups.length"
      :groups="groups"
      :off="off"
      class="relative z-20 flex-none"
      :style="{ marginTop: togglesInset }"
      :class="inPanel ? 'px-3 pb-3' : 'px-4 pt-3 pb-3 compact:px-3 compact:pt-[68px]'"
      @update:off="setOff"
    />
    <!-- Main content area with explicit scroll -->
    <div
      ref="scrollContainerRef"
      :class="inPanel ? (groups.length ? 'px-3 pb-3' : 'p-3') : groups.length ? 'px-4 pb-4' : 'p-4 pt-20'"
      class="flex-1 overflow-x-auto overflow-y-auto min-h-0 custom-scrollbar"
    >
      <div v-if="loading" class="flex items-center justify-center h-full text-content-tertiary">
        Loading grid...
      </div>

      <div v-else-if="error" class="flex items-center justify-center h-full text-red-500">
        {{ error }}
      </div>

      <div v-else-if="rows && cols && (!shownRows.length || !shownCols.length)" class="flex h-full" data-testid="grid-empty">
        <EmptyState icon="photo" title="Nothing to show" action-label="Show all" @action="setOff({})" />
      </div>

      <div v-else>
        <!-- Grid display -->
        <div class="inline-block">
          <table class="border-collapse border-spacing-0">
            <!-- Column headers -->
            <!-- Labels nest: a header row for each one that still differs. -->
            <thead v-if="colLevels.length">
              <tr v-for="level in colLevels" :key="level.name">
                <th
                  v-if="rowHeaders.length > 0"
                  class="sticky left-0 z-10 bg-slideshow-matt px-3 pr-4 text-right align-top text-xs leading-5 font-normal text-content-tertiary"
                  :style="{ width: rowHeaderWidth + 'px', minWidth: rowHeaderWidth + 'px' }"
                >{{ level.name }}</th>
                <th v-else class="w-0"></th>
                <th
                  v-for="run in level.runs"
                  :key="run.start"
                  :colspan="run.span"
                  class="px-1.5 pb-1.5 text-left align-top text-sm font-medium text-content-secondary"
                  :class="startsGroup(run.start) ? 'pl-6' : ''"
                >
                  <!-- A heading over several columns stays put while they scroll. -->
                  <div v-if="run.span > 1" class="border-b border-edge-subtle pb-1.5">
                    <span class="sticky inline-block" :style="{ left: (rowHeaders.length ? rowHeaderWidth : 0) + 6 + 'px' }">{{ run.value }}</span>
                  </div>
                  <div v-else class="line-clamp-4 max-w-48" :title="run.value">{{ run.value }}</div>
                </th>
              </tr>
            </thead>
            <thead v-else-if="colHeaders.length > 0">
              <tr>
                <th class="sticky left-0 z-10 bg-slideshow-matt" :style="{ width: rowHeaderWidth + 'px', minWidth: rowHeaderWidth + 'px' }"></th>
                <th
                  v-for="(header, idx) in shownColHeaders"
                  :key="'col-' + idx"
                  class="font-medium text-content-secondary p-3 text-center align-bottom cursor-pointer hover:text-content transition-colors"
                  :class="colHeaderFontClass"
                  :style="colHeadersExpanded
                    ? { width: 'auto', minWidth: colHeaderWidth + 'px' }
                    : { width: colHeaderWidth + 'px', minWidth: colHeaderWidth + 'px' }"
                  @click="toggleColHeaders"
                >
                  <div
                    :class="[
                      'text-left',
                      colHeadersExpanded ? 'whitespace-pre-wrap' : colHeaderClampClass
                    ]"
                  >
                    {{ header }}
                  </div>
                </th>
              </tr>
            </thead>

            <tbody>
              <tr v-for="rowIdx in shownRows.length" :key="'row-' + rowIdx">
                <!-- Row header -->
                <td
                  v-if="rowHeaders.length > 0"
                  class="sticky left-0 z-10 bg-slideshow-matt font-medium text-content-secondary p-3 pr-4 align-top cursor-pointer hover:text-content transition-colors text-right overflow-hidden"
                  :class="rowHeaderFontClass"
                  :style="rowHeadersExpanded
                    ? { width: 'auto', maxWidth: '576px' }
                    : { width: rowHeaderWidth + 'px', minWidth: rowHeaderWidth + 'px', maxWidth: rowHeaderWidth + 'px' }"
                  @click="toggleRowHeaders"
                >
                  <div
                    :class="[
                      rowHeadersExpanded ? 'whitespace-pre-wrap' : rowHeaderClampClass
                    ]"
                  >
                    {{ shownRowHeaders[rowIdx - 1] || '' }}
                  </div>
                </td>
                <td v-else class="w-0"></td>

                <!-- Cells -->
                <td
                  v-for="colIdx in shownCols.length"
                  :key="'cell-' + rowIdx + '-' + colIdx"
                  class="p-1.5 align-top"
                  :class="startsGroup(colIdx - 1) ? 'pl-6' : ''"
                >
                  <div
                    :class="[
                      'group w-48 h-48 bg-base rounded overflow-hidden cursor-pointer transition-all relative',
                      isCellSelected(rowIdx - 1, colIdx - 1)
                        ? 'ring-2 ring-selection ring-inset'
                        : isSelectedCell(rowIdx - 1, colIdx - 1)
                          ? 'ring-2 ring-selection ring-inset'
                          : 'hover:ring-2 hover:ring-selection/60'
                    ]"
                    @click="selectCell(rowIdx - 1, colIdx - 1)"
                  >
                    <MediaImage
                      v-if="getCellContent(rowIdx - 1, colIdx - 1)?.resolved"
                      :media-id="mediaIdOf(getCellContent(rowIdx - 1, colIdx - 1).resolved)"
                      :file-hash="getCellContent(rowIdx - 1, colIdx - 1).resolved.file_hash"
                      :file-path="getCellContent(rowIdx - 1, colIdx - 1).resolved.file_path"
                      :file-format="getCellContent(rowIdx - 1, colIdx - 1).resolved.file_format"
                      thumbnail
                      :thumbnail-size="256"
                      :draggable="false"
                      container-class="w-full h-full"
                      img-class="w-full h-full object-cover"
                    />
                    <div v-else class="w-full h-full flex items-center justify-center text-content-muted">
                      <svg class="w-8 h-8" fill="none" viewBox="0 0 24 24" stroke-width="1" stroke="currentColor" data-stroke="own">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M2.25 15.75l5.159-5.159a2.25 2.25 0 013.182 0l5.159 5.159m-1.5-1.5l1.409-1.409a2.25 2.25 0 013.182 0l2.909 2.909m-18 3.75h16.5a1.5 1.5 0 001.5-1.5V6a1.5 1.5 0 00-1.5-1.5H3.75A1.5 1.5 0 002.25 6v12a1.5 1.5 0 001.5 1.5zm10.5-11.25h.008v.008h-.008V8.25zm.375 0a.375.375 0 11-.75 0 .375.375 0 01.75 0z" />
                      </svg>
                    </div>

                    <TileMarkerToggles
                      v-if="!multiSelectMode && mediaIdOf(getCellContent(rowIdx - 1, colIdx - 1)?.resolved) != null"
                      :media-id="mediaIdOf(getCellContent(rowIdx - 1, colIdx - 1).resolved)"
                    />
                    <button
                      v-if="isEmbeddedCell(getCellContent(rowIdx - 1, colIdx - 1))"
                      class="absolute right-2 top-2 z-10 flex h-7 w-7 items-center justify-center rounded-md bg-zinc-950/80 text-content-muted opacity-0 transition-all hover:text-content group-hover:opacity-100 disabled:opacity-100"
                      :disabled="savingMediaIds.has(mediaIdOf(getCellContent(rowIdx - 1, colIdx - 1).resolved))"
                      title="Keep in All Assets"
                      @click.stop="keepCell(getCellContent(rowIdx - 1, colIdx - 1))"
                    >
                      <svg viewBox="0 0 20 20" fill="currentColor" class="h-4 w-4">
                        <path fill-rule="evenodd" d="M4.25 3A2.25 2.25 0 002 5.25v11.69c0 .839.968 1.306 1.624.782L10 12.62l6.376 5.102A1 1 0 0018 16.94V5.25A2.25 2.25 0 0015.75 3H4.25z" clip-rule="evenodd" />
                      </svg>
                    </button>

                    <!-- Selection checkbox - always visible in multi-select mode -->
                    <div
                      v-if="multiSelectMode && getCellContent(rowIdx - 1, colIdx - 1)?.resolved"
                      class="absolute top-2 left-2 z-10 pointer-events-none"
                    >
                      <div :class="[
                        'w-6 h-6 bg-black/60 backdrop-blur-md border-2 rounded-md flex items-center justify-center transition-all',
                        isCellSelected(rowIdx - 1, colIdx - 1) ? 'bg-selection border-selection' : 'border-edge-strong'
                      ]">
                        <svg v-if="isCellSelected(rowIdx - 1, colIdx - 1)" class="w-4 h-4 text-white" fill="none" viewBox="0 0 24 24" stroke-width="3" stroke="currentColor" data-stroke="own">
                          <path stroke-linecap="round" stroke-linejoin="round" d="M4.5 12.75l6 6 9-13.5" />
                        </svg>
                      </div>
                    </div>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch, computed, onMounted, onUnmounted, nextTick } from 'vue'
import { MediaImage } from '../media'
import TileMarkerToggles from '../media/TileMarkerToggles.vue'
import GridToggles from './GridToggles.vue'
import EmptyState from '../EmptyState.vue'
import { gridLayout, headingLevels, labelText, readLabels, toggleGroups, varyingNames, visibleIndices } from '../../utils/gridToggles'
import { useGridToggles } from '../../composables/useGridToggles'
import { useMarkers } from '../../composables/useMarkers'
import axios from 'axios'
import { useAssetApi } from '../../composables/useAssetApi'
import { addToast } from '../../composables/useToasts'
import { useOwnerProject } from '../../composables/useProjectScope'

const props = defineProps({
  mediaId: {
    type: Number,
    required: true
  },
  // When viewing a cell (grid view mode), highlight the selected cell
  selectedRow: {
    type: Number,
    default: null
  },
  selectedCol: {
    type: Number,
    default: null
  },
  // Multi-select mode for compare feature
  multiSelectMode: {
    type: Boolean,
    default: false
  },
  // Room the toggles leave above themselves, when the slideshow's top bar isn't
  // taking any and its buttons float over the grid.
  togglesInset: {
    type: String,
    default: '0px'
  },
  // In the artifact panel there is no slideshow chrome to clear at the top.
  inPanel: {
    type: Boolean,
    default: false
  }
})
const { loadMarkersForMedia } = useMarkers()

const emit = defineEmits(['back', 'select-cell', 'selection-change', 'loaded'])

const gridContainerRef = ref(null)
const scrollContainerRef = ref(null)
const loading = ref(true)
const error = ref(null)
const title = ref('')
const description = ref('')
const rows = ref(0)
const cols = ref(0)
const rowHeaders = ref([])
const colHeaders = ref([])
const cells = ref([])
const savingMediaIds = ref(new Set())
const { promoteContextualMedia } = useAssetApi()
// Kept members land in the working project, like everything made inside it.
const keepProjectId = useOwnerProject()

// Track expanded headers (all rows or all cols together)
const rowHeadersExpanded = ref(false)
const colHeadersExpanded = ref(false)

// Multi-select state for compare feature
const selectedCells = ref(new Set()) // Set of "row-col" keys

// Build a lookup map for cells, keyed by where each sits in the whole grid
const cellMap = ref(new Map())

// ---------- toggles ----------
// From here on, "row" and "col" in the template, the events and the exposed
// methods count what's showing; shownRows/shownCols map back to the whole grid.
const viewId = ref(null)
const layout = ref('')
const colLabels = ref(null)
const rowLabels = ref(null)
const { off, setOff } = useGridToggles(() => viewId.value)
const groups = computed(() => toggleGroups(colLabels.value, rowLabels.value))
const shownCols = computed(() => visibleIndices(cols.value, 'col', colLabels.value, off.value))
const shownRows = computed(() => visibleIndices(rows.value, 'row', rowLabels.value, off.value))
const shownColHeaders = computed(() => shownCols.value.map(i => colHeaders.value[i]))
const shownRowHeaders = computed(() => {
  const names = varyingNames(rowLabels.value, shownRows.value)
  return shownRows.value.map(i => (names.length && labelText(rowLabels.value[i], names)) || rowHeaders.value[i])
})
const colLevels = computed(() => headingLevels(colLabels.value, shownCols.value))
// A little air before each new outer heading.
function startsGroup(at) {
  return at > 0 && colLevels.value.length > 1 && colLevels.value[0].runs.some(run => run.start === at)
}
// A cell picked for a comparison is dropped once it's switched off.
watch([shownRows, shownCols], ([rowsNow, colsNow]) => {
  const kept = [...selectedCells.value].filter(key => {
    const [row, col] = key.split('-').map(Number)
    return rowsNow.includes(row) && colsNow.includes(col)
  })
  if (kept.length === selectedCells.value.size) return
  selectedCells.value = new Set(kept)
  emitSelectionChange()
})
const cellKey = (row, col) => `${shownRows.value[row]}-${shownCols.value[col]}`

// Adaptive sizing tiers: 'compact' | 'medium' | 'expanded'
// Based on max header length across all headers in that dimension
function getHeaderTier(headers) {
  if (!headers || headers.length === 0) return 'compact'
  const maxLen = Math.max(...headers.map(h => (h || '').length))
  if (maxLen <= 25) return 'compact'    // Short labels: "LoRA A", "Step 1"
  if (maxLen <= 80) return 'medium'     // Medium: "Flux Dev with LoRA weights"
  return 'expanded'                      // Long: paragraphs, prompts
}

const rowHeaderTier = computed(() => getHeaderTier(rowHeaders.value))
const colHeaderTier = computed(() => getHeaderTier(colHeaders.value))

// Row header width in pixels based on tier
const rowHeaderWidth = computed(() => {
  switch (rowHeaderTier.value) {
    case 'compact': return 128    // short labels
    case 'medium': return 160     // medium phrases
    case 'expanded': return 192   // matches image width
  }
})

const rowHeaderFontClass = computed(() => {
  switch (rowHeaderTier.value) {
    case 'compact': return 'text-base'  // 16px
    case 'medium': return 'text-sm'     // 14px
    case 'expanded': return 'text-xs'   // 12px
  }
})

const rowHeaderClampClass = computed(() => {
  switch (rowHeaderTier.value) {
    case 'compact': return 'line-clamp-2'
    case 'medium': return 'line-clamp-4'
    case 'expanded': return 'line-clamp-6'
  }
})

// Column header styling based on tier
const colHeaderWidth = computed(() => {
  switch (colHeaderTier.value) {
    case 'compact': return 195    // Match image width roughly
    case 'medium': return 200
    case 'expanded': return 220
  }
})

const colHeaderFontClass = computed(() => {
  switch (colHeaderTier.value) {
    case 'compact': return 'text-base'
    case 'medium': return 'text-sm'
    case 'expanded': return 'text-xs'
  }
})

const colHeaderClampClass = computed(() => {
  switch (colHeaderTier.value) {
    case 'compact': return 'line-clamp-2'
    case 'medium': return 'line-clamp-4'
    case 'expanded': return 'line-clamp-6'
  }
})

function toggleRowHeaders() {
  rowHeadersExpanded.value = !rowHeadersExpanded.value
}

function toggleColHeaders() {
  colHeadersExpanded.value = !colHeadersExpanded.value
}

function handleWheelNative(e) {
  // Shift+wheel scrolls horizontally
  if (e.shiftKey) {
    const delta = e.deltaY !== 0 ? e.deltaY : e.deltaX
    if (delta !== 0 && scrollContainerRef.value) {
      e.preventDefault()
      scrollContainerRef.value.scrollLeft += delta
    }
  }
}

async function loadContent() {
  loading.value = true
  error.value = null
  // Reset expanded state when loading new content
  rowHeadersExpanded.value = false
  colHeadersExpanded.value = false

  try {
    const response = await axios.get(`/api/media/${props.mediaId}/content`)
    const data = response.data

    title.value = data.title || ''
    description.value = data.description || ''
    rows.value = data.rows || 0
    cols.value = data.cols || 0
    rowHeaders.value = data.row_headers || []
    colHeaders.value = data.col_headers || []
    cells.value = data.cells || []
    colLabels.value = readLabels(data.col_labels, cols.value)
    rowLabels.value = readLabels(data.row_labels, rows.value)
    viewId.value = data.view_id || props.mediaId
    layout.value = gridLayout(data)

    // Build cell lookup map
    cellMap.value.clear()
    for (const cell of cells.value) {
      const key = `${cell.row}-${cell.col}`
      cellMap.value.set(key, cell)
    }
    loadMarkersForMedia(cells.value.map(cell => mediaIdOf(cell.resolved)).filter(id => id != null))

    emit('loaded', { title: title.value, description: description.value })
  } catch (e) {
    console.error('Failed to load grid content:', e)
    error.value = 'Failed to load grid content'
  } finally {
    loading.value = false
  }
}

function getCellContent(row, col) {
  return cellMap.value.get(cellKey(row, col)) || null
}

function mediaIdOf(media) {
  return media?.id ?? media?.media_id ?? undefined
}

function isEmbeddedCell(cell) {
  return !!cell?.resolved && !cell.resolved.asset_id && !cell.resolved.saved_asset_id
}

async function keepCell(cell) {
  const mediaId = mediaIdOf(cell?.resolved)
  if (!mediaId || savingMediaIds.value.has(mediaId)) return
  savingMediaIds.value = new Set([...savingMediaIds.value, mediaId])
  try {
    const result = await promoteContextualMedia(mediaId, keepProjectId.value)
    cell.resolved.saved_asset_id = result.asset.asset_id
    addToast('Kept in All Assets', 'success')
  } catch (error) {
    addToast(error?.response?.data?.detail || 'Could not keep cell', 'error')
  } finally {
    const next = new Set(savingMediaIds.value)
    next.delete(mediaId)
    savingMediaIds.value = next
  }
}

function isSelectedCell(row, col) {
  return props.selectedRow === row && props.selectedCol === col
}

// Check if a cell is selected for multi-select/compare
function isCellSelected(row, col) {
  return selectedCells.value.has(cellKey(row, col))
}

// Toggle cell selection in multi-select mode
function toggleCellSelection(row, col) {
  const key = cellKey(row, col)
  const cell = getCellContent(row, col)
  if (!cell?.resolved) return

  const newSet = new Set(selectedCells.value)
  if (newSet.has(key)) {
    newSet.delete(key)
  } else {
    newSet.add(key)
  }
  selectedCells.value = newSet
  emitSelectionChange()
}

// Emit selection change event with cell details
function emitSelectionChange() {
  const selectedList = []
  for (const key of selectedCells.value) {
    const [row, col] = key.split('-').map(Number)
    const cell = cellMap.value.get(key)
    if (cell?.resolved) {
      selectedList.push({
        row,
        col,
        mediaId: mediaIdOf(cell.resolved),
        fileHash: cell.resolved.file_hash
      })
    }
  }
  emit('selection-change', selectedList)
}

// Clear all selections
function clearSelection() {
  selectedCells.value = new Set()
  emitSelectionChange()
}

function selectCell(row, col) {
  const cell = getCellContent(row, col)
  if (!cell?.resolved) return

  // In multi-select mode, toggle selection instead of navigating
  if (props.multiSelectMode) {
    toggleCellSelection(row, col)
    return
  }

  // Normal mode: emit event with cell info and grid data for the parent to handle
  const gridData = getGridData()
  emit('select-cell', { row, col, cell: gridData.cellMap.get(`${row}-${col}`), gridData })
}

// Handle keyboard navigation within the grid
function handleKeydown(event) {
  // These are handled by SlideshowMode when in grid view mode
  // This is just for focus management
}

// The grid as it's showing: stepping through it skips what's switched off.
function getGridData() {
  const map = new Map()
  shownRows.value.forEach((_, row) => shownCols.value.forEach((_, col) => {
    const cell = getCellContent(row, col)
    if (cell) map.set(`${row}-${col}`, { ...cell, row, col })
  }))
  return {
    rows: shownRows.value.length,
    cols: shownCols.value.length,
    title: title.value,
    cells: [...map.values()],
    cellMap: map,
    rowHeaders: shownRowHeaders.value,
    colHeaders: shownColHeaders.value,
    layout: layout.value,
    shownRows: shownRows.value,
    shownCols: shownCols.value
  }
}

defineExpose({ getCellContent, getGridData, clearSelection })

onMounted(async () => {
  loadContent()

  await nextTick()
  if (scrollContainerRef.value) {
    scrollContainerRef.value.addEventListener('wheel', handleWheelNative, { passive: false })
  }
  // Focus the grid container for keyboard navigation
  if (gridContainerRef.value) {
    gridContainerRef.value.focus()
  }
})

onUnmounted(() => {
  if (scrollContainerRef.value) {
    scrollContainerRef.value.removeEventListener('wheel', handleWheelNative)
  }
})

watch(() => props.mediaId, () => {
  // Clear selections when switching to a different grid
  selectedCells.value = new Set()
  loadContent()
})

// Clear selections when exiting multi-select mode
watch(() => props.multiSelectMode, (newValue) => {
  if (!newValue) {
    selectedCells.value = new Set()
  }
})
</script>
