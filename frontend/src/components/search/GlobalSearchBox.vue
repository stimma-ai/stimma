<template>
  <div ref="rootRef" class="relative min-w-0 global-search-box">
    <!-- Search field -->
    <div
      class="flex items-center gap-1.5 h-[34px] w-full min-w-0 rounded-lg border pl-2.5 pr-1 transition-colors"
      :class="isOpen
        ? 'bg-surface border-accent/50 ring-2 ring-accent/40'
        : hasLocalSearch
          ? 'border-transparent bg-transparent hover:bg-overlay-faint hover:border-edge-subtle'
          : 'bg-overlay-subtle border-edge-subtle hover:border-edge'"
    >
      <svg class="w-3.5 h-3.5 flex-shrink-0 text-content-muted" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-5.197-5.197m0 0A7.5 7.5 0 105.196 5.196a7.5 7.5 0 0010.607 10.607z" />
      </svg>
      <!-- Project scope chip (seeded from the current project; ✕ or Backspace-on-empty removes) -->
      <button
        v-if="scopeProject"
        class="flex-shrink-0 flex items-center gap-1 max-w-[150px] pl-1.5 pr-1 py-[3px] rounded-md bg-accent/15 border border-accent/50 text-accent text-[11px] leading-none cursor-pointer hover:bg-accent/25 transition-colors"
        title="Remove project scope (Backspace)"
        @click="clearScope"
      >
        <ArchiveBoxIcon class="w-3 h-3 flex-shrink-0" />
        <span class="truncate">{{ scopeProject.name || 'Untitled Project' }}</span>
        <svg class="w-2.5 h-2.5 flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="2.5" stroke="currentColor">
          <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
        </svg>
      </button>
      <input
        ref="inputRef"
        v-model="query"
        type="text"
        placeholder="Search or jump to…"
        class="flex-1 min-w-0 bg-transparent border-none outline-none text-[13px] text-content placeholder:text-content-muted"
        spellcheck="false"
        autocomplete="off"
        @focus="openDropdown"
        @blur="handleInputBlur"
        @keydown="handleKeydown"
        @keyup="handleKeyup"
      />
      <span
        v-if="!isOpen"
        class="flex-shrink-0 text-[10.5px] text-content-muted border border-edge bg-overlay-faint rounded px-1.5 py-px select-none"
      >{{ isMac ? '⌘K' : 'Ctrl K' }}</span>
      <VoiceInputButton
        ref="voiceBtn"
        :get-text="getQueryText"
        :set-text="setQueryText"
        :focus="focusInput"
        icon-class="w-4 h-4"
        surface="global_search"
      />
    </div>

    <!-- Dropdown -->
    <div
      v-if="isOpen && (sections.length > 0 || query.trim() || loading)"
      ref="dropdownRef"
      class="absolute top-[calc(100%+0.5rem)] left-1/2 -translate-x-1/2 w-[560px] max-h-[70vh] overflow-y-auto custom-scrollbar bg-surface border border-edge-subtle rounded-lg shadow-lg z-menu"
    >
      <template v-for="(section, sIdx) in sections" :key="section.title">
        <div v-if="sIdx > 0" class="border-t border-edge-subtle"></div>
        <div class="py-1.5">
          <div class="flex items-center justify-between px-3.5 pt-1 pb-0.5">
            <div class="text-xs font-semibold text-content-secondary">
              {{ section.title }}<span v-if="section.count && section.count > section.items.length" class="ml-1.5 font-normal text-content-muted/70 font-mono tabular-nums">{{ section.count }}</span>
            </div>
            <button
              v-if="section.action"
              :data-search-idx="section.action.index"
              class="text-[11px] rounded px-1.5 py-0.5 -my-0.5 cursor-pointer transition-colors"
              :class="section.action.index === selectedIndex ? 'bg-accent/15 text-accent' : 'text-accent/80 hover:text-accent'"
              @mouseenter="selectedIndex = section.action.index"
              @click="activateItem(section.action)"
            >{{ section.action.label }}</button>
          </div>

          <!-- Asset thumbnail strip -->
          <div v-if="section.strip" class="flex gap-1.5 px-3.5 py-1.5">
            <button
              v-for="item in section.items"
              :key="item.key"
              :data-search-idx="item.index"
              class="w-16 h-16 rounded-lg overflow-hidden flex-shrink-0 border transition-all cursor-pointer"
              :class="item.index === selectedIndex ? 'border-accent ring-2 ring-accent/40' : 'border-edge-subtle hover:border-edge-strong'"
              @mouseenter="selectedIndex = item.index"
              @click="activateItem(item)"
            >
              <MediaImage
                :media-id="item.data.media_id || item.data.id"
                :asset-id="item.data.asset_id ?? undefined"
                :file-hash="item.data.file_hash"
                :thumbnail="true"
                :thumbnail-size="128"
                :draggable="false"
                :enable-context-menu="false"
                container-class="w-full h-full"
                class="w-full h-full object-cover"
              />
            </button>
          </div>

          <!-- Standard rows -->
          <template v-else>
            <button
              v-for="item in section.items"
              :key="item.key"
              :data-search-idx="item.index"
              class="w-full flex items-center gap-2.5 px-3.5 py-2 text-left cursor-pointer transition-colors"
              :class="item.index === selectedIndex ? 'bg-accent/15' : 'hover:bg-overlay-subtle'"
              @mouseenter="selectedIndex = item.index"
              @click="activateItem(item)"
            >
              <!-- Icon: sidebar treatments — chat/collection previews when present,
                   plain nav glyphs otherwise; cloud tool marks stay untinted
                   (brand colors) per TaskTypeToolList -->
              <div
                class="w-6 h-6 flex-shrink-0 flex items-center justify-center"
                :class="isEscapeKind(item.kind) ? 'text-accent'
                  : ((item.kind === 'tool' || item.kind === 'tool-instance') && item.provider?.cloud) ? ''
                  : 'text-content-secondary'"
              >
                <div v-if="item.kind === 'chat' && item.data?.thumbnail" class="w-6 h-6 rounded-full overflow-hidden">
                  <MediaImage
                    :media-id="item.data.thumbnail.media_id"
                    :file-hash="item.data.thumbnail.file_hash || undefined"
                    :thumbnail="true"
                    :thumbnail-size="64"
                    :draggable="false"
                    :enable-context-menu="false"
                    container-class="w-full h-full"
                    class="w-full h-full object-cover"
                  />
                </div>
                <div v-else-if="item.kind === 'asset'" class="w-6 h-6 rounded-md overflow-hidden bg-matte border border-edge-subtle">
                  <MediaImage
                    :media-id="item.data.media_id || item.data.id"
                    :asset-id="item.data.asset_id ?? undefined"
                    :file-hash="item.data.file_hash"
                    :thumbnail="true"
                    :thumbnail-size="64"
                    :draggable="false"
                    :enable-context-menu="false"
                    container-class="w-full h-full"
                    class="w-full h-full object-cover"
                  />
                </div>
                <div v-else-if="item.kind === 'collection' && item.data?.preview_items?.length" class="w-6 h-6 rounded overflow-hidden bg-overlay-subtle">
                  <div class="grid grid-cols-2 gap-px w-full h-full">
                    <MediaImage
                      v-for="preview in item.data.preview_items.slice(0, 4)"
                      :key="`${item.key}-${preview.media_id}`"
                      :media-id="preview.media_id"
                      :asset-id="preview.asset_id ?? undefined"
                      :file-hash="preview.file_hash || undefined"
                      :thumbnail="true"
                      :thumbnail-size="64"
                      :draggable="false"
                      :enable-context-menu="false"
                      container-class="w-full h-full"
                      class="w-full h-full object-cover"
                    />
                  </div>
                </div>
                <div v-else-if="item.kind === 'tool' || item.kind === 'tool-instance'" class="w-4 h-4">
                  <ToolIcon :tool="toolForIcon(item)" bare :ring="false" />
                </div>
                <svg v-else-if="item.kind === 'collection'" class="w-4 h-4" viewBox="0 0 20 20" fill="currentColor">
                  <path d="M3.75 3A1.75 1.75 0 002 4.75v3.5C2 9.216 2.784 10 3.75 10h3.5C8.216 10 9 9.216 9 8.25v-3.5C9 3.784 8.216 3 7.25 3h-3.5zM3.75 11A1.75 1.75 0 002 12.75v3.5c0 .966.784 1.75 1.75 1.75h3.5A1.75 1.75 0 009 16.25v-3.5A1.75 1.75 0 007.25 11h-3.5zM11 4.75A1.75 1.75 0 0112.75 3h3.5c.966 0 1.75.784 1.75 1.75v3.5A1.75 1.75 0 0116.25 10h-3.5A1.75 1.75 0 0111 8.25v-3.5zM12.75 11A1.75 1.75 0 0011 12.75v3.5c0 .966.784 1.75 1.75 1.75h3.5A1.75 1.75 0 0018 16.25v-3.5A1.75 1.75 0 0016.25 11h-3.5z" />
                </svg>
                <ArchiveBoxIcon v-else-if="item.kind === 'project'" class="w-4 h-4" />
                <svg v-else class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" :d="iconPathFor(item)" />
                </svg>
              </div>
              <!-- Text -->
              <div class="flex-1 min-w-0">
                <div class="flex items-center gap-1.5 min-w-0">
                  <div
                    class="text-[13px] truncate"
                    :class="isEscapeKind(item.kind) ? 'text-accent' : item.index === selectedIndex ? 'text-accent-hi' : 'text-content'"
                  >
                    <template v-if="item.highlight">
                      <template v-for="(seg, i) in matchSegments(item.label, query)" :key="i"><span :class="seg.match ? 'text-accent font-semibold' : ''">{{ seg.text }}</span></template>
                    </template>
                    <template v-else>{{ item.label }}</template>
                  </div>
                  <!-- Project tag: instance rows show their own project; under
                       scope, tool/preset rows open the project flavor -->
                  <span
                    v-if="item.kind === 'tool-instance' && item.data?.projectName"
                    class="flex-shrink-0 inline-flex items-center gap-1 rounded-full bg-overlay-subtle px-1.5 py-0.5 text-[10px] font-medium text-content-secondary"
                  >
                    <ArchiveBoxIcon class="w-3 h-3 flex-shrink-0" />
                    <span class="truncate max-w-[100px]">{{ item.data.projectName }}</span>
                  </span>
                  <!-- Unscoped results roll up every project; items in one say which. -->
                  <span
                    v-if="item.projectName"
                    class="flex-shrink-0 inline-flex items-center gap-1 rounded-full bg-overlay-subtle px-1.5 py-0.5 text-[10px] font-medium text-content-secondary"
                  >
                    <ArchiveBoxIcon class="w-3 h-3 flex-shrink-0" />
                    <span class="truncate max-w-[100px]">{{ item.projectName }}</span>
                  </span>
                  <span
                    v-if="(item.kind === 'tool' || item.kind === 'preset') && scopeProject"
                    class="flex-shrink-0 inline-flex items-center gap-1 rounded-full bg-overlay-subtle px-1.5 py-0.5 text-[10px] font-medium text-content-secondary"
                  >
                    <ArchiveBoxIcon class="w-3 h-3 flex-shrink-0" />
                    <span class="truncate max-w-[100px]">{{ scopeProject.name || 'Untitled Project' }}</span>
                  </span>
                </div>
                <div v-if="item.sub" class="text-[11.5px] text-content-tertiary truncate">{{ item.sub }}</div>
              </div>
              <!-- Trailing columns: provider glyph, then a fixed-width
                   right-aligned time column so rows line up. -->
              <span v-if="item.provider || item.meta" class="flex-shrink-0 pl-3 inline-flex items-center gap-2 text-[11.5px] text-content-muted">
                <ToolProviderLabel v-if="item.provider" :cloud="!!item.provider.cloud" :provider-name="item.provider.name" />
                <span v-if="item.meta" class="w-[52px] text-right font-mono tabular-nums whitespace-nowrap">{{ item.meta }}</span>
              </span>
            </button>
          </template>
        </div>
      </template>

      <div v-if="failedSearchSections.length" role="status" class="flex flex-wrap items-center gap-2 px-3.5 py-3 text-xs text-content-secondary" data-search-failures>
        <span>Could not search: {{ failedSearchSections.join(', ') }}.</span>
        <Button variant="ghost" size="sm" @mousedown.prevent @click="retrySearch">Retry failed searches</Button>
      </div>
      <div v-if="loading" class="px-3.5 py-4 text-[12.5px] text-content-muted">
        Searching…
      </div>

      <!-- Footer hints -->
      <div class="flex items-center gap-3.5 px-3.5 py-2 border-t border-edge-subtle bg-overlay-faint text-[11px] text-content-muted select-none">
        <span><kbd class="font-sans">↑↓</kbd> navigate</span>
        <span><kbd class="font-sans">↵</kbd> open</span>
        <span v-if="query.trim()"><kbd class="font-sans">{{ isMac ? '⌘↵' : 'Ctrl ↵' }}</kbd> all results</span>
        <span><kbd class="font-sans">esc</kbd> close</span>
        <span v-if="voiceSupported" class="ml-auto"><kbd class="font-sans">hold space</kbd> dictate</span>
      </div>
    </div>

  </div>
</template>

<script setup lang="ts">
import { flowsEnabled } from '../../composables/useExperimentalFlows'
import { useWebSocket } from '../../composables/useWebSocket'
import { useSearchTasks } from '../../composables/useSearchTasks'
import { withReadDeadline } from '../../utils/readDeadline'
import Button from '../ui/Button.vue'
import { useLightDismiss } from '../../composables/useLightDismiss'
import { ref, computed, inject, nextTick, watch, onBeforeUnmount, type ComputedRef } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ArchiveBoxIcon } from '@heroicons/vue/24/outline'
import ToolIcon from '../tools/ToolIcon.vue'
import ToolProviderLabel from '../tools/ToolProviderLabel.vue'
import { MediaImage } from '../media'
import VoiceInputButton from '../voice/VoiceInputButton.vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { useAssetApi } from '../../composables/useAssetApi'
import {
  useGlobalSearch,
  useGlobalSearchFocusSignal,
  openSearchResult,
  matchSegments,
  type EntitySearchResults,
  type MediaSearchHit,
  type SearchResultKind, assetDisplayTitle, type AssetGroup } from '../../composables/useGlobalSearch'
import { recentEntities, type RecentEntity } from '../../composables/useRecentEntities'
import { useWorkingContext } from '../../composables/useWorkingContext'
import { countOutside, outsideLabel, recentsInScope, type OutsideCount } from '../../utils/searchScope'
import { toolTabRoute, type WorkspaceTab } from '../../composables/useWorkspaceTabs'
import { useProvidersApi, type ProviderToolSummary } from '../../composables/useProvidersApi'
import { supported as voiceSupported } from '../../composables/useVoiceInput'
import { useTelemetry } from '../../composables/useTelemetry'
import { isStimmaCloudTool } from '../../utils/stimmaCloud'
import { formatRelativeTime } from '../../utils/timeFormat'
import { encodeMediaType } from '../../composables/useUrlState'

interface SelectableItem {
  key: string
  kind: SearchResultKind | 'tool-instance' | 'asset' | 'contextual' | 'browse-prompt' | 'browse-visual' | 'outside'
  label: string
  sub?: string
  meta?: string
  /** Provider treatment (tools): name with Stimma Cloud branding when cloud. */
  provider?: { name: string; cloud: boolean }
  /** Which asset flavor this thumbnail belongs to (assets only). */
  set?: 'prompt' | 'visual'
  highlight?: boolean
  /** Owning project, shown on unscoped results that live in one. */
  projectName?: string
  data: any
  index: number
}

interface Section {
  title: string
  items: SelectableItem[]
  strip?: boolean
  /** True match count for the group when known (asset groups). */
  count?: number
  /** Right-aligned header action (the strip's "View all" escape hatch). */
  action?: SelectableItem
}

function isEscapeKind(kind: SelectableItem['kind']): boolean {
  return kind === 'browse-prompt' || kind === 'browse-visual' || kind === 'outside'
}

const DROPDOWN_ENTITY_LIMIT = 5
const DROPDOWN_TOOL_LIMIT = 6
const DROPDOWN_MEDIA_LIMIT = 6
const DROPDOWN_ASSET_GROUPS = 3
const DROPDOWN_ASSET_ROWS = 4
const DEBOUNCE_MS = 150
// Unscoped entity fetch used only to count matches outside the scope.
const OUTSIDE_ENTITY_LIMIT = 20
const ALL_ASSET_GROUPS = 10 // every asset type the search groups by

const router = useRouter()
const route = useRoute()
const { searchEntities, searchTools, searchOpenToolInstances, searchAssetGroups, searchMediaVisual } = useGlobalSearch()
const { getContextualMedia } = useAssetApi()
const { fetchProvidersAndTools } = useProvidersApi()
const { getProject } = useMediaApi()
const { projects: knownProjects, activeProjectId } = useWorkingContext()
const { track } = useTelemetry()
const focusSignal = useGlobalSearchFocusSignal()

// Result kinds are a closed enum; query text is never tracked.
function trackResultOpened(kind: string) {
  track('search_result_opened', {
    kind,
    surface: 'dropdown',
    scoped: !!scopeProject.value,
  }, 'feature')
}

const isMac = navigator.platform.toUpperCase().includes('MAC')

const inputRef = ref<HTMLInputElement | null>(null)
const dropdownRef = ref<HTMLElement | null>(null)
const voiceBtn = ref<any>(null)
const query = ref('')
const isOpen = ref(false)
// A list page carries its own field, which is the primary visible search there;
// the global one rests as an outline only (same geometry, shortcut intact).
const hasLocalSearch = computed(() => ['collections', 'chats', 'flows', 'all-tools'].includes(String(route.name)))
const { loading, failed: failedSearchSections, run: runSearchTasks, retry: retrySearch, cancel: cancelSearch } = useSearchTasks()
const selectedIndex = ref(0)

// Project scope chip. Seeded from the app-level project context (same
// working context as the sidebar) each time the dropdown opens fresh;
// removable per-session via the chip's ✕ or Backspace on an empty input.
const injectedProjectScope = inject<ComputedRef<{ id: number; name: string } | null>>(
  'searchProjectScope',
  computed(() => null),
)
const scopeProject = ref<{ id: number; name: string } | null>(null)

const entityResults = ref<EntitySearchResults | null>(null)
const toolResults = ref<ProviderToolSummary[]>([])
const openInstanceResults = ref<WorkspaceTab[]>([])
const assetGroupResults = ref<AssetGroup[]>([])
const visualMediaResults = ref<MediaSearchHit[]>([])
const contextualMediaResults = ref<Array<MediaSearchHit & { root_kind: string; root_id: string }>>([])
const toolById = ref<Map<string, ProviderToolSummary>>(new Map())
const recents = ref<RecentEntity[]>([])
const outside = ref<OutsideCount | null>(null)

function projectNameFor(projectId: number | null | undefined, fallback?: string | null): string | undefined {
  if (projectId == null || scopeProject.value) return undefined
  return fallback || knownProjects.value.find(p => p.id === projectId)?.name || 'Untitled project'
}

// --- Voice wiring (standard hold-space contract) ---
function getQueryText() { return query.value }
function setQueryText(text: string) { query.value = text }
function focusInput() { inputRef.value?.focus() }

// --- Sections ---

const sections = computed<Section[]>(() => {
  let index = 0
  const next = (item: Omit<SelectableItem, 'index'>): SelectableItem => ({ ...item, index: index++ })
  const result: Section[] = []

  if (!query.value.trim()) {
    if (recents.value.length > 0) {
      result.push({
        title: 'Recent',
        items: recentsInScope(recents.value, scopeProject.value?.id ?? null).slice(0, 8).map(r => {
          const time = formatRelativeTime(new Date(r.lastVisited).toISOString())
          if (r.type === 'tool') {
            const tool = toolById.value.get(r.id)
            return next({
              key: `recent:tool:${r.id}`,
              kind: 'tool',
              label: tool?.name || r.name,
              provider: tool ? { name: tool.provider_name, cloud: isStimmaCloudTool(tool) } : undefined,
              meta: time,
              data: { full_tool_id: r.id },
            })
          }
          return next({
            key: `recent:${r.type}:${r.id}`,
            kind: r.type,
            label: r.name,
            projectName: projectNameFor(r.projectId),
            // Time only — the row's left icon already conveys the type, so the
            // trailing column stays a uniform width and lines up across rows.
            meta: time,
            data: { id: r.id },
          })
        }),
      })
    }
    return result
  }

  const e = entityResults.value
  if (toolResults.value.length > 0 || openInstanceResults.value.length > 0) {
    // Open instances rank first: enter on them SWITCHES. Catalog rows below
    // are the open-fresh gesture — enter on those opens a new tab and never
    // surprises by stealing an existing one. The "Active Tools" / "All Tools"
    // section split carries that meaning, so catalog rows need no per-row badge.
    if (openInstanceResults.value.length > 0) {
      result.push({
        title: 'Active tools',
        items: openInstanceResults.value.map(tab => {
          const catalogTool = toolById.value.get(tab.entityId)
          return next({
            key: `tool-instance:${tab.id}`,
            kind: 'tool-instance',
            label: tab.customName || tab.displayName,
            sub: tab.customName ? tab.displayName : undefined,
            provider: catalogTool
              ? { name: catalogTool.provider_name, cloud: isStimmaCloudTool(catalogTool) }
              : undefined,
            highlight: true,
            data: tab,
          })
        }),
      })
    }
    if (toolResults.value.length > 0) {
      result.push({
        title: openInstanceResults.value.length > 0 ? 'All tools' : 'Tools',
        items: toolResults.value.map(t => next({
          key: `tool:${t.full_tool_id}`,
          kind: 'tool',
          label: t.name,
          provider: { name: t.provider_name, cloud: isStimmaCloudTool(t) },
          highlight: true,
          data: t,
        })),
      })
    }
  }
  const entitySections: Array<[string, SearchResultKind, keyof EntitySearchResults]> = [
    ['Chats', 'chat', 'chats'],
    ['Flows', 'flow', 'flows'],
    ['Collections', 'collection', 'collections'],
    ['Projects', 'project', 'projects'],
    ['Presets', 'preset', 'presets'],
  ]
  for (const [title, kind, field] of entitySections) {
    if (kind === 'flow' && !flowsEnabled.value) continue
    const hits = (e?.[field] as any[]) || []
    if (!Array.isArray(hits) || hits.length === 0) continue
    result.push({
      title,
      items: hits.map((hit: any) => next({
        key: `${kind}:${hit.id}`,
        kind,
        label: hit.name || `Untitled ${kind}`,
        sub: kind === 'preset' ? (toolById.value.get(hit.tool_id)?.name || undefined) : undefined,
        projectName: kind === 'chat' || kind === 'flow' || kind === 'collection' ? projectNameFor(hit.project_id, hit.project_name) : undefined,
        meta: hit.updated_at ? formatRelativeTime(hit.updated_at) : undefined,
        highlight: true,
        data: hit,
      })),
    })
  }
  // The app's asset-search duality: prompt text vs CLIP visual similarity.
  // Each strip carries its own "View all" escape hatch in the header — the
  // action gets its index BEFORE the thumbnails so arrow-key order matches
  // the visual top-to-bottom layout.
  // Asset matches, one group per media type: deliverables as named rows,
  // raw media as thumbnail strips. The dropdown shows the first few groups;
  // the full breakdown lives on the results page.
  for (const group of assetGroupResults.value) {
    const action = next({
      key: `browse-prompt:${group.filterKey}`,
      kind: 'browse-prompt',
      label: 'View all',
      data: { filterKey: group.filterKey },
    })
    if (group.titled) {
      result.push({
        title: group.label,
        count: group.total,
        action,
        items: group.items.slice(0, DROPDOWN_ASSET_ROWS).map(m => next({
          key: `asset:prompt:${m.id}`,
          kind: 'asset',
          label: assetDisplayTitle(m),
          highlight: true,
          meta: m.asset_created_at || m.created_date ? formatRelativeTime(m.asset_created_at || m.created_date) : undefined,
          set: 'prompt',
          data: m,
        })),
      })
    } else {
      result.push({
        title: group.label,
        count: group.total,
        strip: true,
        action,
        items: group.items.slice(0, DROPDOWN_MEDIA_LIMIT).map(m => next({
          key: `asset:prompt:${m.id}`,
          kind: 'asset',
          label: '',
          set: 'prompt',
          data: m,
        })),
      })
    }
  }
  if (visualMediaResults.value.length > 0) {
    const action = next({
      key: 'browse-visual',
      kind: 'browse-visual',
      label: 'View all',
      data: null,
    })
    result.push({
      title: 'Visual matches',
      strip: true,
      action,
      items: visualMediaResults.value.map(m => next({
        key: `asset:visual:${m.id}`,
        kind: 'asset',
        label: '',
        set: 'visual',
        data: m,
      })),
    })
  }
  const visibleContextual = contextualMediaResults.value.filter(m => flowsEnabled.value || m.root_kind !== 'flow_run')
  if (visibleContextual.length > 0) {
    result.push({
      title: 'In chats and runs',
      strip: true,
      items: visibleContextual.map(m => next({
        key: `contextual:${m.root_kind}:${m.root_id}:${m.id}`,
        kind: 'contextual',
        label: '',
        data: m,
      })),
    })
  }
  if (scopeProject.value && outside.value && outside.value.count > 0) {
    result.push({
      title: 'Elsewhere',
      items: [next({
        key: 'outside',
        kind: 'outside',
        label: outsideLabel(outside.value, scopeProject.value.name),
        meta: 'Show all',
        data: null,
      })],
    })
  }
  return result
})

const flatItems = computed<SelectableItem[]>(() =>
  sections.value.flatMap(s => s.action ? [s.action, ...s.items] : s.items),
)

// --- Search execution ---

let debounceTimer: ReturnType<typeof setTimeout> | null = null
let searchSeq = 0

watch([query, flowsEnabled], () => {
  searchSeq++
  cancelSearch()
  if (debounceTimer) clearTimeout(debounceTimer)
  debounceTimer = setTimeout(runSearch, DEBOUNCE_MS)
})

// The results outlive the dropdown. A picture changed since they were read, so
// the next opening reads them again.
let picturesChanged = false
onBeforeUnmount(useWebSocket().on('asset_current_revision_changed', () => { picturesChanged = true }))

async function runSearch() {
  picturesChanged = false
  const q = query.value.trim()
  const seq = ++searchSeq
  entityResults.value = null
  toolResults.value = []
  openInstanceResults.value = []
  assetGroupResults.value = []
  visualMediaResults.value = []
  contextualMediaResults.value = []
  outside.value = null
  selectedIndex.value = 0
  if (!q) return runSearchTasks([])
  const projectId = scopeProject.value?.id ?? null
  if (projectId != null) void countOutsideMatches(q, projectId, seq)
  openInstanceResults.value = searchOpenToolInstances(q, 5, projectId)
  if (openInstanceResults.value.length) void ensureToolCatalog()
  return runSearchTasks([
    { label: 'Chats, collections, flows and projects', read: signal => searchEntities(q, DROPDOWN_ENTITY_LIMIT, projectId, signal), apply: entities => {
      entityResults.value = entities
      if (entities.presets.length) void ensureToolCatalog()
    } },
    { label: 'Tools', read: signal => searchTools(q, DROPDOWN_TOOL_LIMIT, signal), apply: tools => { toolResults.value = tools } },
    { label: 'Assets', read: signal => searchAssetGroups(q, Math.max(DROPDOWN_ASSET_ROWS, DROPDOWN_MEDIA_LIMIT), DROPDOWN_ASSET_GROUPS, projectId, signal), apply: groups => { assetGroupResults.value = groups } },
    { label: 'Visual matches', read: signal => searchMediaVisual(q, DROPDOWN_MEDIA_LIMIT, projectId, signal), apply: items => { visualMediaResults.value = items } },
    ...(projectId == null ? [{ label: 'In chats and runs', read: (signal: AbortSignal) => getContextualMedia({ q, limit: DROPDOWN_MEDIA_LIMIT * 3 }, { signal }), apply: (payload: any) => {
      const seen = new Set<number>()
      contextualMediaResults.value = (payload.groups || []).flatMap((group: any) =>
        (group.items || []).map((media: MediaSearchHit) => ({ ...media, root_kind: group.root_kind, root_id: group.root_id })),
      ).filter((media: MediaSearchHit) => {
        if (seen.has(media.id)) return false
        seen.add(media.id)
        return true
      }).slice(0, DROPDOWN_MEDIA_LIMIT)
    } }] : []),
  ])
}

// Inside a project, also run the unscoped search to tell the user what lies
// outside it. Asset totals compare every type, scoped and unscoped.
async function countOutsideMatches(q: string, projectId: number, seq: number) {
  const totals = (groups: AssetGroup[]) => groups.reduce((sum, g) => sum + g.total, 0)
  let counts
  try {
    counts = await withReadDeadline(signal => Promise.all([
      searchEntities(q, OUTSIDE_ENTITY_LIMIT, null, signal),
      searchAssetGroups(q, 1, ALL_ASSET_GROUPS, null, signal),
      searchAssetGroups(q, 1, ALL_ASSET_GROUPS, projectId, signal),
    ]))
  } catch { return }
  const [global, globalAssets, scopedAssets] = counts
  if (seq !== searchSeq) return
  outside.value = countOutside(global, projectId, OUTSIDE_ENTITY_LIMIT, {
    scoped: totals(scopedAssets), global: totals(globalAssets),
  })
}

async function ensureToolCatalog() {
  if (toolById.value.size > 0) return
  try {
    const { tools } = await fetchProvidersAndTools()
    toolById.value = new Map(tools.map(t => [t.full_tool_id, t]))
  } catch {}
}

/** Resolve the full catalog tool for ToolIcon; sidebar-style fallback shape. */
function toolForIcon(item: SelectableItem): any {
  const id = item.kind === 'tool-instance' ? item.data?.entityId : item.data?.full_tool_id
  const catalogTool = id ? toolById.value.get(id) : undefined
  if (catalogTool) return catalogTool
  if (item.data?.provider_id) return item.data // search results are catalog summaries
  return { id, full_tool_id: id, task_types: [] }
}

// --- Open/close ---

function openDropdown() {
  // Seed the scope chip from the current project on a fresh open only, so
  // removing it mid-session sticks until the dropdown is closed and reopened.
  // On the /search page itself there is no project chrome — inherit the
  // page's own scope (?project=) so the chip stays coherent with it.
  if (!isOpen.value) {
    const project = injectedProjectScope.value
    if (project) {
      scopeProject.value = { id: project.id, name: project.name || '' }
    } else if (route.name === 'search' && route.query.project) {
      const id = parseInt(String(route.query.project), 10)
      if (Number.isFinite(id)) {
        scopeProject.value = scopeProject.value?.id === id
          ? scopeProject.value
          : { id, name: '' }
        void resolveScopeName(id)
      } else {
        scopeProject.value = null
      }
    } else {
      scopeProject.value = null
    }
    track('search_opened', { scoped: !!scopeProject.value }, 'feature')
  }
  if (!isOpen.value && picturesChanged) void runSearch()
  recents.value = recentEntities(30)
  isOpen.value = true
  selectedIndex.value = 0
  // Recents tool rows resolve display name / provider / mark from the catalog.
  void ensureToolCatalog()
}

function clearScope() {
  scopeProject.value = null
  inputRef.value?.focus()
  void runSearch()
}

async function resolveScopeName(id: number) {
  try {
    const project = await getProject(id)
    if (scopeProject.value?.id === id && project?.name) {
      scopeProject.value = { id, name: project.name }
    }
  } catch {}
}

function closeDropdown() {
  isOpen.value = false
}

const rootRef = ref<HTMLElement | null>(null)
useLightDismiss({
  isOpen: () => isOpen.value,
  inside: () => [rootRef.value],
  close: () => {
    closeDropdown()
    // The press is used up, so it doesn't blur the field; do it here so the
    // next click into the field opens the results again.
    inputRef.value?.blur()
  },
  // With nothing showing yet there is nothing to dismiss; let the press act.
  consume: () => !!dropdownRef.value,
})

// Keep the keyboard selection visible in the scrollable dropdown.
watch(selectedIndex, async (idx) => {
  await nextTick()
  dropdownRef.value
    ?.querySelector(`[data-search-idx="${idx}"]`)
    ?.scrollIntoView({ block: 'nearest' })
})

// Close on navigation and when Cmd+K is pressed anywhere.
watch(() => route.fullPath, closeDropdown)
watch(focusSignal, () => {
  inputRef.value?.focus()
  inputRef.value?.select()
  openDropdown()
})

// --- Keyboard ---

function handleKeydown(e: KeyboardEvent) {
  // Hold-space dictation (quick space types normally).
  voiceBtn.value?.handleInputKeydown(e)
  if (e.defaultPrevented) return

  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault()
    if (!isOpen.value) { openDropdown(); return }
    const count = flatItems.value.length
    if (count === 0) return
    const delta = e.key === 'ArrowDown' ? 1 : -1
    selectedIndex.value = (selectedIndex.value + delta + count) % count
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const q = query.value.trim()
    if ((e.metaKey || e.ctrlKey) && q) {
      goToFullResults()
      return
    }
    const item = flatItems.value[selectedIndex.value]
    if (item) activateItem(item)
    else if (q) goToFullResults()
  } else if (e.key === 'Escape') {
    e.preventDefault()
    closeDropdown()
    inputRef.value?.blur()
  } else if (e.key === 'Backspace' && !query.value && scopeProject.value) {
    e.preventDefault()
    clearScope()
  }
}

function handleKeyup(e: KeyboardEvent) {
  voiceBtn.value?.handleInputKeyup(e)
}

// --- Activation ---

function scopeQuery(): Record<string, string> {
  return scopeProject.value ? { project: String(scopeProject.value.id) } : {}
}

function goToFullResults() {
  const q = query.value.trim()
  if (!q) return
  trackResultOpened('all_results')
  cancelDictation()
  closeDropdown()
  inputRef.value?.blur()
  router.push({ name: 'search', query: { q, ...scopeQuery() } })
}

// Abort dictation whenever the input loses focus mid-hold — otherwise the
// space keyup never reaches the input and the mic keeps recording.
function cancelDictation() {
  voiceBtn.value?.cancel?.()
}

function handleInputBlur() {
  cancelDictation()
}

function activateItem(item: SelectableItem) {
  trackResultOpened(item.kind.replace('-', '_'))
  cancelDictation()
  if (item.kind === 'asset') {
    // Slideshows live inside the content area (sidebar stays visible) — hand
    // off to the search page, which opens its inline slideshow on this item
    // within the matching asset flavor's result set.
    const q = query.value.trim()
    closeDropdown()
    inputRef.value?.blur()
    router.push({
      name: 'search',
      query: { q, slideshow: String(item.data.id), sset: item.set || 'prompt', ...scopeQuery() },
    })
    return
  }
  if (item.kind === 'contextual') {
    closeDropdown()
    inputRef.value?.blur()
    if (item.data.root_kind === 'chat') {
      router.push({ name: 'chat', params: { id: item.data.root_id } })
    } else if (item.data.root_kind === 'flow_run') {
      router.push({ name: 'flow', params: { id: item.data.root_id } })
    } else {
      router.push({ name: 'search', query: { q: query.value.trim(), ...scopeQuery() } })
    }
    return
  }
  if (item.kind === 'outside') {
    // Show all = the unscoped results, right here.
    clearScope()
    return
  }
  if (item.kind === 'tool-instance') {
    // Switch to the open instance — enter never spawns.
    closeDropdown()
    inputRef.value?.blur()
    router.push(toolTabRoute(item.data as WorkspaceTab))
    return
  }
  closeDropdown()
  inputRef.value?.blur()
  if (isEscapeKind(item.kind)) {
    // Prompt matches → browse's prompt filter; visual matches → CLIP text
    // search. Scope carries into the filter cart as the project filter.
    const browseQuery: Record<string, string> =
      item.kind === 'browse-prompt'
        ? { pq: query.value.trim() }
        : { stt: query.value.trim() }
    if (item.kind === 'browse-prompt' && item.data?.filterKey) browseQuery.mt = encodeMediaType(item.data.filterKey)
    if (scopeProject.value) browseQuery.prj = String(scopeProject.value.id)
    else {
      // Unscoped asset matches include project assets; inside a project the
      // unscoped view lives at the top level rather than the project's assets.
      browseQuery.include_projects = '1'
      if (activeProjectId.value != null) browseQuery.library = '1'
    }
    router.push({ name: 'browse', query: browseQuery })
    return
  }
  // Catalog tool rows in query results are the open-fresh gesture; recents
  // and everything else route normally (the router guard focuses the
  // most-recent open instance).
  const forceNewInstance = item.kind === 'tool' && item.key.startsWith('tool:')
  openSearchResult(router, item.kind as SearchResultKind, item.data, scopeProject.value?.id ?? null, { forceNewInstance })
}

// --- Plain stroke glyphs, matching the sidebar's nav icons exactly ---

const CHAT_ICON = 'M20.25 8.511c.884.284 1.5 1.128 1.5 2.097v4.286c0 1.136-.847 2.1-1.98 2.193-.34.027-.68.052-1.02.072v3.091l-3-3c-1.354 0-2.694-.055-4.02-.163a2.115 2.115 0 01-.825-.242m9.345-8.334a2.126 2.126 0 00-.476-.095 48.64 48.64 0 00-8.048 0c-1.131.094-1.976 1.057-1.976 2.192v4.286c0 .837.46 1.58 1.155 1.951m9.345-8.334V6.637c0-1.621-1.152-3.026-2.76-3.235A48.455 48.455 0 0011.25 3c-2.115 0-4.198.137-6.24.402-1.608.209-2.76 1.614-2.76 3.235v6.226c0 1.621 1.152 3.026 2.76 3.235.577.075 1.157.14 1.74.194V21l4.155-4.155'
const FLOW_ICON = 'M3.75 13.5l10.5-11.25L12 10.5h8.25L9.75 21.75 12 13.5H3.75z'
const PRESET_ICON = 'M10.5 6h9.75M10.5 6a1.5 1.5 0 11-3 0m3 0a1.5 1.5 0 10-3 0M3.75 6H7.5m3 12h9.75m-9.75 0a1.5 1.5 0 01-3 0m3 0a1.5 1.5 0 00-3 0m-3.75 0H7.5m9-6h3.75m-3.75 0a1.5 1.5 0 01-3 0m3 0a1.5 1.5 0 00-3 0m-9.75 0h9.75'
const SEARCH_ICON = 'M21 21l-5.197-5.197m0 0A7.5 7.5 0 105.196 5.196a7.5 7.5 0 0010.607 10.607z'

function iconPathFor(item: SelectableItem): string {
  if (item.kind === 'chat') return CHAT_ICON
  if (item.kind === 'flow') return FLOW_ICON
  if (item.kind === 'preset') return PRESET_ICON
  return SEARCH_ICON
}

// --- Lifecycle ---

onBeforeUnmount(() => {
  searchSeq++
  cancelSearch()
  if (debounceTimer) clearTimeout(debounceTimer)
})
</script>

<style scoped>
/* Stimma Cloud provider treatment (same as TaskTypeToolList) */
.stimma-gradient-text {
  background: linear-gradient(135deg, #0d9488, #06b6d4, #6366f1);
  -webkit-background-clip: text;
  -webkit-text-fill-color: transparent;
  background-clip: text;
  font-weight: 500;
}
</style>
