<template>
  <div class="relative h-full flex flex-col bg-base">
    <!-- Slideshow for asset results -->
    <SlideshowMode
      v-if="slideshowState.active"
      :total-count="slideshowState.totalCount"
      :start-index="slideshowState.startIndex"
      :page-provider="slideshowState.pageProvider"
      :inline="true"
      @close="exitSlideshow"
      @update:current-media-id="updateCurrentMediaId"
    />

    <div v-else class="h-full overflow-y-auto custom-scrollbar">
      <div class="max-w-[960px] mx-auto px-page py-8 compact:py-3">
        <!-- Compact viewports have no omnibox; the query field lives here. -->
        <form v-if="isCompact" class="mb-4" @submit.prevent="submitCompactQuery">
          <input
            v-model="compactQuery"
            type="search"
            enterkeyhint="search"
            :placeholder="flowsEnabled ? 'Search assets, collections, chats, flows, tools' : 'Search assets, collections, chats, tools'"
            class="w-full min-h-11 bg-overlay-subtle rounded-md px-3 py-2 text-[15px] text-content placeholder:text-content-muted border border-transparent focus:border-accent focus-visible:ring-2 ring-accent/40 outline-none"
          />
        </form>
        <!-- Header (landing-page scale) -->
        <div class="flex items-center gap-2.5">
          <h1 class="text-xl font-semibold leading-none text-content">
            <template v-if="q">Results for “{{ q }}”</template>
            <template v-else>Search</template>
          </h1>
          <button
            v-if="scopeProjectId != null"
            class="flex items-center gap-1 max-w-[200px] pl-2 pr-1.5 py-1 rounded-md bg-blue-500/15 border border-blue-500/50 text-blue-400 text-xs cursor-pointer hover:bg-blue-500/25 transition-colors"
            title="Remove project scope"
            @click="clearScope"
          >
            <span class="truncate">in {{ scopeProjectName || 'project' }}</span>
            <svg class="w-3 h-3 flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="2.5" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
        <div class="text-sm text-content-tertiary mt-2 mb-8 min-h-[1.25rem]">
          <template v-if="loading">Searching…</template>
          <template v-else-if="q && totalCount > 0">{{ totalCount }} {{ totalCount === 1 ? 'match' : 'matches' }} across {{ matchedKindsLabel }}</template>
        </div>

        <div v-if="failedSearchSections.length" role="status" class="mb-6 flex flex-wrap items-center gap-3 text-sm text-content-secondary" data-search-failures>
          <span>Could not search: {{ failedSearchSections.join(', ') }}. Results may be incomplete.</span>
          <Button variant="secondary" size="sm" @click="retrySearch">Retry failed searches</Button>
        </div>

        <!-- Skeleton while the first results for this query load -->
        <div v-if="showSkeleton" class="space-y-10 pb-12">
          <section v-for="s in 2" :key="`skc-${s}`">
            <div class="h-3 w-24 rounded bg-overlay-subtle animate-pulse mb-4"></div>
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2">
              <div v-for="i in 3" :key="i" class="h-[62px] rounded-lg bg-overlay-subtle animate-pulse"></div>
            </div>
          </section>
          <section v-for="s in 2" :key="`ska-${s}`">
            <div class="h-3 w-32 rounded bg-overlay-subtle animate-pulse mb-4"></div>
            <div class="grid grid-cols-4 md:grid-cols-6 lg:grid-cols-8 gap-1.5">
              <div v-for="i in 16" :key="i" class="aspect-square rounded-media bg-overlay-subtle animate-pulse"></div>
            </div>
          </section>
        </div>

        <!-- Cold landing: no query yet -->
        <div v-else-if="!q" class="py-24">
          <EmptyState
            icon="search"
            title="Search Stimma"
            subtitle="Tools, chats, flows, collections, projects, and assets — press ⌘K anywhere"
          />
        </div>

        <!-- No matches at all: one empty state with the library escape hatches -->
        <div v-else-if="totalCount === 0 && !loading && failedSearchSections.length === 0" class="py-24 flex flex-col gap-6">
          <EmptyState
            icon="search"
            :title="`No matches for “${q}”`"
            subtitle="Nothing by that name — the library search casts a wider net"
          />
          <div class="flex items-center justify-center gap-8">
            <router-link
              :to="{ name: 'browse', query: browseQueryFor('pq') }"
              class="text-sm text-blue-400 hover:text-blue-300 transition-colors"
            >Search prompts in Browse →</router-link>
            <router-link
              :to="{ name: 'browse', query: browseQueryFor('stt') }"
              class="text-sm text-blue-400 hover:text-blue-300 transition-colors"
            >Search visually in Browse →</router-link>
          </div>
        </div>

        <div v-else class="space-y-10 pb-12">
          <!-- Tools -->
          <section v-if="toolResults.length > 0">
            <div class="flex items-baseline gap-2.5 mb-3">
              <h2 class="text-xs font-semibold text-content-secondary">Tools</h2>
              <span class="font-mono text-[11px] tabular-nums text-content-muted/70">{{ toolResults.length }}</span>
              <router-link
                :to="{ name: 'all-tools', query: { q } }"
                class="ml-auto text-xs text-content-muted hover:text-content-secondary transition-colors compact:min-h-11 compact:inline-flex compact:items-center compact:px-2 compact:-mr-2"
              >View all</router-link>
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2">
              <button
                v-for="tool in toolResults"
                :key="tool.full_tool_id"
                @click="open('tool', tool)"
                class="flex items-center gap-3 px-3 py-2.5 rounded-lg border border-edge-subtle hover:bg-overlay-faint transition-colors text-left bg-transparent cursor-pointer"
              >
                <ToolIcon :tool="tool" size="md" :ring="false" />
                <div class="flex-1 min-w-0">
                  <div class="flex items-center gap-1.5 min-w-0">
                    <HighlightedName :text="tool.name" :query="q" />
                    <ProjectTag v-if="scopeProjectId != null" :name="scopeProjectName" />
                  </div>
                  <div
                    class="text-xs truncate mt-0.5"
                    :class="isStimmaCloudTool(tool) ? 'stimma-gradient-text' : 'text-content-muted'"
                  >{{ tool.provider_name }}</div>
                </div>
              </button>
            </div>
          </section>

          <!-- Entity sections -->
          <section v-for="section in entitySections" :key="section.title">
            <div class="flex items-baseline gap-2.5 mb-3">
              <h2 class="text-xs font-semibold text-content-secondary">{{ section.title }}</h2>
              <span class="font-mono text-[11px] tabular-nums text-content-muted/70">{{ section.hits.length }}</span>
              <router-link
                v-if="section.viewAll"
                :to="section.viewAll"
                class="ml-auto text-xs text-content-muted hover:text-content-secondary transition-colors compact:min-h-11 compact:inline-flex compact:items-center compact:px-2 compact:-mr-2"
              >View all</router-link>
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2">
              <button
                v-for="hit in section.hits"
                :key="hit.id"
                @click="open(section.kind, hit)"
                @contextmenu="handleEntityContextMenu($event, section.kind, hit)"
                class="flex items-center gap-3 px-3 py-2.5 rounded-lg border border-edge-subtle hover:bg-overlay-faint transition-colors text-left bg-transparent cursor-pointer"
              >
                <!-- Chat/collection previews, same treatment as the home screen & sidebar -->
                <div v-if="section.kind === 'chat' && hit.thumbnail" class="flex-shrink-0 w-10 h-10 rounded-media overflow-hidden">
                  <MediaImage
                    :media-id="hit.thumbnail.media_id"
                    :file-hash="hit.thumbnail.file_hash || undefined"
                    :thumbnail="true"
                    :thumbnail-size="64"
                    :draggable="false"
                    :enable-context-menu="false"
                    container-class="w-full h-full"
                    class="w-full h-full object-cover"
                  />
                </div>
                <div v-else-if="section.kind === 'collection' && hit.preview_items?.length" class="flex-shrink-0 w-10 h-10 rounded-media overflow-hidden bg-overlay-subtle">
                  <div class="grid grid-cols-2 gap-[1px] w-full h-full">
                    <MediaImage
                      v-for="item in hit.preview_items.slice(0, 4)"
                      :key="`${hit.id}-${item.media_id}`"
                      :media-id="item.media_id"
                      :asset-id="item.asset_id ?? undefined"
                      :file-hash="item.file_hash || undefined"
                      :thumbnail="true"
                      :thumbnail-size="64"
                      :draggable="false"
                      :enable-context-menu="false"
                      container-class="w-full h-full"
                      class="w-full h-full object-cover"
                    />
                  </div>
                </div>
                <EntityIcon v-else-if="section.entityIcon" :type="section.entityIcon" size="md" shape="rounded" />
                <div v-else class="w-10 h-10 rounded-lg flex-shrink-0 flex items-center justify-center bg-overlay-faint border border-edge-subtle text-content-secondary">
                  <svg class="w-icon-nav h-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                    <path stroke-linecap="round" stroke-linejoin="round" :d="PRESET_ICON" />
                  </svg>
                </div>
                <div class="flex-1 min-w-0">
                  <div class="flex items-center gap-1.5 min-w-0">
                    <HighlightedName :text="hit.name || `Untitled ${section.kind}`" :query="q" />
                    <!-- Presets are part of tools: under scope they open the project flavor -->
                    <ProjectTag v-if="section.kind === 'preset' && scopeProjectId != null" :name="scopeProjectName" />
                  </div>
                  <div class="text-xs text-content-muted truncate mt-0.5">
                    <template v-if="section.kind === 'preset' && toolById.get(hit.tool_id)">{{ toolById.get(hit.tool_id).name }} · <span :class="isStimmaCloudTool(toolById.get(hit.tool_id)) ? 'stimma-cloud-text font-medium' : ''">{{ toolProviderDisplayName(toolById.get(hit.tool_id), '') }}</span></template>
                    <span v-else-if="hit.updated_at" class="font-mono tabular-nums">{{ formatRelativeTime(hit.updated_at) }}</span>
                  </div>
                </div>
              </button>
            </div>
          </section>

          <!-- Assets, one section per media type. Deliverables (packages,
               layouts, sets, grids, sprites) are named rows like chats and
               collections; raw media are thumbnail grids. Visual (CLIP) matches
               keep their own section. Empty sections are hidden. -->
          <section v-for="assetSection in assetSections" :key="assetSection.key">
            <div class="flex items-baseline gap-2.5 mb-3">
              <h2 class="text-xs font-semibold text-content-secondary">{{ assetSection.title }}</h2>
              <span class="font-mono text-[11px] tabular-nums text-content-muted/70">{{ assetSection.total }}</span>
              <router-link
                :to="{ name: 'browse', query: assetSection.browseQuery }"
                class="ml-auto text-xs text-content-muted hover:text-content-secondary transition-colors compact:min-h-11 compact:inline-flex compact:items-center compact:px-2 compact:-mr-2"
              >View all</router-link>
            </div>
            <div v-if="assetSection.titled" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2">
              <button
                v-for="(media, index) in assetSection.items"
                :key="media.id"
                class="flex items-center gap-3 px-3 py-2.5 rounded-lg border border-edge-subtle hover:bg-overlay-faint transition-colors text-left bg-transparent cursor-pointer"
                @click="openAssetFromGrid(assetSection, index)"
              >
                <div class="flex-shrink-0 w-10 h-10 rounded-media overflow-hidden bg-matte border border-edge-subtle">
                  <MediaImage
                    :media-id="mediaIdOf(media)"
                    :asset-id="assetIdOf(media) ?? undefined"
                    :file-hash="media.file_hash"
                    :thumbnail="true"
                    :thumbnail-size="128"
                    :draggable="false"
                    :enable-context-menu="false"
                    container-class="w-full h-full"
                    class="w-full h-full object-cover"
                  />
                </div>
                <div class="flex-1 min-w-0">
                  <HighlightedName :text="assetDisplayTitle(media)" :query="q" />
                  <div class="text-xs text-content-muted truncate mt-0.5">
                    {{ assetSection.singular }}<template v-if="media.asset_created_at || media.created_date"> · <span class="font-mono tabular-nums">{{ formatRelativeTime(media.asset_created_at || media.created_date) }}</span></template>
                  </div>
                </div>
              </button>
            </div>
            <div v-else class="grid grid-cols-4 md:grid-cols-6 lg:grid-cols-8 gap-1.5">
              <div
                v-for="(media, index) in assetSection.items"
                :key="media.id"
                class="aspect-square rounded-media overflow-hidden cursor-pointer bg-matte hover:opacity-80 transition-opacity"
                @click="openAssetFromGrid(assetSection, index)"
              >
                <MediaImage
                  :media-id="mediaIdOf(media)"
                  :asset-id="assetIdOf(media) ?? undefined"
                  :file-hash="media.file_hash"
                  :thumbnail="true"
                  :thumbnail-size="256"
                  container-class="w-full h-full"
                  class="w-full h-full object-cover"
                />
              </div>
            </div>
          </section>

          <!-- Working chat/run results stay discoverable without filling All Assets. -->
          <section v-if="visibleContextualGroups.length > 0">
            <div class="mb-3 flex items-baseline gap-2.5">
              <h2 class="text-xs font-semibold text-content-secondary">In chats and runs</h2>
              <span class="font-mono text-[11px] tabular-nums text-content-muted/70">{{ contextualCount }}</span>
            </div>
            <div class="space-y-3">
              <div v-for="group in visibleContextualGroups" :key="`${group.root_kind}:${group.root_id}`" class="rounded-lg border border-edge-subtle bg-overlay-light p-3">
                <div class="mb-2 flex items-center justify-between gap-3">
                  <button class="truncate bg-transparent text-left text-xs font-medium text-content-secondary hover:text-content" @click="openContextualRoot(group)">
                    {{ contextualRootLabel(group) }}
                  </button>
                </div>
                <div class="grid grid-cols-4 gap-1.5 md:grid-cols-6 lg:grid-cols-8">
                  <div
                    v-for="media in group.items"
                    :key="media.id"
                    class="group relative aspect-square cursor-pointer overflow-hidden rounded-media bg-matte"
                    @click="openContextualRoot(group)"
                  >
                    <MediaImage
                      :media-id="media.id"
                      :file-hash="media.file_hash"
                      :thumbnail="true"
                      :thumbnail-size="256"
                      container-class="h-full w-full"
                      class="h-full w-full object-cover"
                    />
                    <button
                      class="absolute right-1 top-1 flex h-6 w-6 items-center justify-center rounded bg-zinc-950/80 text-content-muted opacity-0 transition-all hover:text-content group-hover:opacity-100 disabled:opacity-100"
                      :disabled="savedContextualIds.has(media.id)"
                      :title="savedContextualIds.has(media.id) ? 'Kept in All Assets' : 'Keep in All Assets'"
                      :aria-label="savedContextualIds.has(media.id) ? 'Kept in All Assets' : 'Keep in All Assets'"
                      @click.stop="saveContextual(media.id)"
                    >
                      <svg v-if="savedContextualIds.has(media.id)" viewBox="0 0 20 20" fill="currentColor" class="h-3.5 w-3.5">
                        <path fill-rule="evenodd" d="M16.704 4.153a.75.75 0 01.143 1.051l-8 10.5a.75.75 0 01-1.127.075l-4.5-4.5a.75.75 0 011.06-1.06l3.894 3.893 7.48-9.816a.75.75 0 011.05-.143z" clip-rule="evenodd" />
                      </svg>
                      <svg v-else viewBox="0 0 20 20" fill="currentColor" class="h-3.5 w-3.5">
                        <path fill-rule="evenodd" d="M4.25 3A2.25 2.25 0 002 5.25v11.69c0 .839.968 1.306 1.624.782L10 12.62l6.376 5.102A1 1 0 0018 16.94V5.25A2.25 2.25 0 0015.75 3H4.25z" clip-rule="evenodd" />
                      </svg>
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </section>

        </div>
      </div>
    </div>

    <EntityContextMenu
      @open="handleContextMenuOpen"
      @delete="handleContextMenuDelete"
      @rename="handleContextMenuRename"
      @move-to-project="handleContextMenuMoveToProject"
    />
  </div>
</template>

<script setup lang="ts">
import { flowsEnabled } from '../composables/useExperimentalFlows'
import { useSearchTasks } from '../composables/useSearchTasks'
import Button from '../components/ui/Button.vue'
import { useEntityMove } from '../composables/useEntityMove'
import { ref, computed, watch, h, defineComponent, onActivated, onDeactivated, onBeforeUnmount, type PropType } from 'vue'
import { useViewport } from '../composables/useViewport'
import { useRoute, useRouter } from 'vue-router'
import { ArchiveBoxIcon } from '@heroicons/vue/24/outline'
import EmptyState from '../components/EmptyState.vue'
import EntityIcon from '../components/EntityIcon.vue'
import EntityContextMenu from '../components/EntityContextMenu.vue'
import { MediaImage } from '../components/media'
import SlideshowMode from '../components/SlideshowMode.vue'
import ToolIcon from '../components/tools/ToolIcon.vue'
import { useSlideshow } from '../composables/useSlideshow'
import { useMediaApi } from '../composables/useMediaApi'
import { useAssetApi } from '../composables/useAssetApi'
import { useFlowsApi } from '../composables/useFlowsApi'
import { useEntityContextMenu, type EntityType } from '../composables/useEntityContextMenu'
import { useToasts } from '../composables/useToasts'
import {
  useGlobalSearch,
  openSearchResult,
  matchSegments,
  type EntitySearchResults,
  type EntitySearchHit,
  type MediaSearchHit,
  type SearchResultKind, assetDisplayTitle, type AssetGroup } from '../composables/useGlobalSearch'
import { useProvidersApi, type ProviderToolSummary } from '../composables/useProvidersApi'
import { useTelemetry } from '../composables/useTelemetry'
import { isStimmaCloudTool, toolProviderDisplayName } from '../utils/stimmaCloud'
import { formatRelativeTime } from '../utils/timeFormat'
import { encodeMediaType } from '../composables/useUrlState'
import { assetIdOf, mediaIdOf } from '../utils/assetIdentity'
import { useWebSocket } from '../composables/useWebSocket'

const PAGE_ENTITY_LIMIT = 24
const PAGE_TOOL_LIMIT = 12
// 16 = exactly two rows of the lg 8-column grid (the app window's minimum
// width guarantees lg); View all covers the rest.
const PAGE_MEDIA_LIMIT = 16
const PAGE_ASSET_GROUPS = 10

const PRESET_ICON = 'M10.5 6h9.75M10.5 6a1.5 1.5 0 11-3 0m3 0a1.5 1.5 0 10-3 0M3.75 6H7.5m3 12h9.75m-9.75 0a1.5 1.5 0 01-3 0m3 0a1.5 1.5 0 00-3 0m-3.75 0H7.5m9-6h3.75m-3.75 0a1.5 1.5 0 01-3 0m3 0a1.5 1.5 0 00-3 0m-9.75 0h9.75'

const route = useRoute()
const router = useRouter()
const { searchEntities, searchTools, searchAssetGroups, searchMediaVisual } = useGlobalSearch()
const { fetchProvidersAndTools } = useProvidersApi()
const { getProject, deleteCollection, restoreCollection, updateCollection } = useMediaApi()
const { getAssetBrowserItem, getContextualMedia, promoteContextualMedia } = useAssetApi()
const { updateFlow, deleteFlow, restoreFlow } = useFlowsApi()
const { slideshowState, enterSlideshow, exitSlideshow, updateCurrentMediaId } = useSlideshow()
const { track } = useTelemetry()
const entityContextMenu = useEntityContextMenu()
const { addToast } = useToasts()

const q = computed(() => String(route.query.q || '').trim())
const { isCompact } = useViewport()
const compactQuery = ref(q.value)
watch(q, (v) => { compactQuery.value = v })
function submitCompactQuery() {
  const next = compactQuery.value.trim()
  router.replace({ query: { ...route.query, q: next || undefined } })
}

// Project scope carried from the omnibox chip (?project=). Removable here too.
const scopeProjectId = computed<number | null>(() => {
  const raw = route.query.project
  if (!raw) return null
  const id = parseInt(String(Array.isArray(raw) ? raw[0] : raw), 10)
  return Number.isFinite(id) ? id : null
})
const scopeProjectName = ref('')

function clearScope() {
  const restQuery = { ...route.query }
  delete restQuery.project
  router.replace({ query: restQuery })
}

const { loading, failed: failedSearchSections, run: runSearchTasks, retry: retrySearch, cancel: cancelSearchTasks } = useSearchTasks()
const showSkeleton = computed(() => loading.value && totalCount.value === 0 && failedSearchSections.value.length === 0)
const entityResults = ref<EntitySearchResults | null>(null)
const toolResults = ref<ProviderToolSummary[]>([])
const assetGroups = ref<AssetGroup[]>([])
// Flat view of every grouped text match: the slideshow walks this list.
const promptResults = computed<MediaSearchHit[]>(() => assetGroups.value.flatMap(group => group.items))
const promptTotal = computed(() => assetGroups.value.reduce((sum, group) => sum + group.total, 0))
const visualResults = ref<MediaSearchHit[]>([])
interface ContextualGroup { root_kind: string; root_id: string; items: MediaSearchHit[] }
const contextualGroups = ref<ContextualGroup[]>([])
const savedContextualIds = ref<Set<number>>(new Set())
const visibleContextualGroups = computed(() => contextualGroups.value.filter(g => flowsEnabled.value || g.root_kind !== 'flow_run'))
const contextualCount = computed(() => visibleContextualGroups.value.reduce((sum, group) => sum + group.items.length, 0))
const toolById = ref<Map<string, any>>(new Map())

// Inline highlight renderer honoring the loose token matcher.
const HighlightedName = defineComponent({
  props: { text: { type: String, required: true }, query: { type: String, required: true } },
  setup(props) {
    return () =>
      h(
        'div',
        { class: 'text-sm text-content font-medium truncate' },
        matchSegments(props.text, props.query).map(seg =>
          seg.match ? h('span', { class: 'text-blue-400 font-semibold' }, seg.text) : seg.text,
        ),
      )
  },
})

// Project pill: under scope, tools/presets open the project flavor.
const ProjectTag = defineComponent({
  props: { name: { type: String as PropType<string>, default: '' } },
  setup(props) {
    return () =>
      h(
        'span',
        { class: 'flex-shrink-0 inline-flex items-center gap-1 rounded-full bg-overlay-subtle px-1.5 py-0.5 text-[10px] font-medium text-content-secondary' },
        [
          h(ArchiveBoxIcon, { class: 'w-3 h-3 flex-shrink-0' }),
          h('span', { class: 'truncate max-w-[100px]' }, props.name || 'Untitled Project'),
        ],
      )
  },
})

interface EntitySection {
  title: string
  kind: SearchResultKind
  hits: EntitySearchHit[]
  entityIcon: 'chat' | 'collection' | 'project' | 'flow' | null
  viewAll: { name: string; query: Record<string, string> } | null
}

const entitySections = computed<EntitySection[]>(() => {
  const e = entityResults.value
  if (!e) return []
  // "View all" carries the query into each landing view's own filter, so the
  // per-type caps here never hide matches for good.
  const defs: Array<[string, SearchResultKind, EntitySearchHit[], EntitySection['entityIcon'], string | null]> = [
    ['Chats', 'chat', e.chats, 'chat', 'chats'],
    ['Flows', 'flow', e.flows, 'flow', 'flows'],
    ['Collections', 'collection', e.collections, 'collection', 'collections'],
    ['Projects', 'project', e.projects, 'project', 'projects'],
    ['Presets', 'preset', e.presets, null, null],
  ]
  return defs
    .filter(([, kind, hits]) => hits.length > 0 && (flowsEnabled.value || kind !== 'flow'))
    .map(([title, kind, hits, entityIcon, routeName]) => ({
      title,
      kind,
      hits,
      entityIcon,
      viewAll: routeName ? { name: routeName, query: { q: q.value } } : null,
    }))
})

interface AssetSection {
  key: string
  /** Which result list the items came from; the slideshow runs over that list. */
  set: 'prompt' | 'visual'
  title: string
  /** Type name for the row subline, e.g. "Package". */
  singular: string
  titled: boolean
  items: MediaSearchHit[]
  total: number
  browseQuery: Record<string, string>
}

function browseQueryFor(param: 'pq' | 'stt', filterKey?: string): Record<string, string> {
  const scope = scopeProjectId.value != null ? { prj: String(scopeProjectId.value) } : {}
  const type = filterKey ? { mt: encodeMediaType(filterKey) } : {}
  return { [param]: q.value, ...type, ...scope }
}

const assetSections = computed<AssetSection[]>(() => {
  if (!q.value) return []
  const grouped: AssetSection[] = assetGroups.value.map(group => ({
    key: `prompt:${group.type}`,
    set: 'prompt' as const,
    title: group.label,
    singular: group.label === 'SVG' ? 'SVG' : group.label.replace(/s$/, ''),
    titled: group.titled,
    items: group.items,
    total: group.total,
    browseQuery: browseQueryFor('pq', group.filterKey),
  }))
  if (visualResults.value.length > 0) {
    grouped.push({
      key: 'visual',
      set: 'visual',
      title: 'Visual matches',
      singular: 'Image',
      titled: false,
      items: visualResults.value,
      total: visualResults.value.length,
      browseQuery: browseQueryFor('stt'),
    })
  }
  return grouped
})

const totalCount = computed(() => {
  const e = entityResults.value
  const entityTotal = e
    ? e.chats.length + (flowsEnabled.value ? e.flows.length : 0) + e.collections.length + e.projects.length + e.presets.length
    : 0
  return entityTotal + toolResults.value.length + promptTotal.value + visualResults.value.length + contextualCount.value
})

const matchedKindsLabel = computed(() => {
  const kinds: string[] = []
  if (toolResults.value.length) kinds.push('tools')
  for (const s of entitySections.value) kinds.push(s.title.toLowerCase())
  if (promptResults.value.length || visualResults.value.length) kinds.push('assets')
  if (contextualCount.value) kinds.push('chat and run media')
  if (kinds.length <= 1) return kinds[0] || ''
  return kinds.slice(0, -1).join(', ') + ' and ' + kinds[kinds.length - 1]
})

let searchSeq = 0
onBeforeUnmount(() => { searchSeq++ })
onDeactivated(() => { searchSeq++; cancelSearchTasks() })
async function runSearch() {
  const seq = ++searchSeq
  const current = q.value
  if (!current || lastLoadedQuery.value !== current) {
    entityResults.value = null
    toolResults.value = []
    assetGroups.value = []
    visualResults.value = []
    contextualGroups.value = []
  }
  if (!current) { lastLoadedQuery.value = null; return runSearchTasks([]) }
  const projectId = scopeProjectId.value
  await runSearchTasks([
    { label: 'Chats, collections, flows and projects', read: signal => searchEntities(current, PAGE_ENTITY_LIMIT, projectId, signal), apply: entities => {
      entityResults.value = entities
      if (entities.presets.length) void ensureToolNames()
    } },
    { label: 'Tools', read: signal => searchTools(current, PAGE_TOOL_LIMIT, signal), apply: tools => { toolResults.value = tools } },
    { label: 'Assets', read: signal => searchAssetGroups(current, PAGE_MEDIA_LIMIT, PAGE_ASSET_GROUPS, projectId, signal), apply: groups => { assetGroups.value = groups } },
    { label: 'Visual matches', read: signal => searchMediaVisual(current, PAGE_MEDIA_LIMIT, projectId, signal), apply: items => { visualResults.value = items } },
    ...(projectId == null ? [{ label: 'In chats and runs', read: (signal: AbortSignal) => getContextualMedia({ q: current, limit: PAGE_MEDIA_LIMIT * 3 }, { signal }), apply: (payload: any) => { contextualGroups.value = payload.groups || [] } }] : []),
  ])
  if (seq !== searchSeq) return
  lastLoadedQuery.value = current
  consumeSlideshowParam()
}

function contextualRootLabel(group: ContextualGroup) {
  if (group.root_kind === 'chat') return `Chat ${group.root_id}`
  if (group.root_kind === 'flow_run') return `Flow run ${group.root_id}`
  if (group.root_kind === 'generation_job') return `Generation ${group.root_id}`
  return `${group.root_kind.replaceAll('_', ' ')} ${group.root_id}`
}

function openContextualRoot(group: ContextualGroup) {
  if (group.root_kind === 'chat') router.push({ name: 'chat', params: { id: group.root_id } })
  else if (group.root_kind === 'flow_run') router.push({ name: 'flow', params: { id: group.root_id } })
}

async function saveContextual(mediaId: number) {
  try {
    await promoteContextualMedia(mediaId)
    savedContextualIds.value = new Set([...savedContextualIds.value, mediaId])
    addToast('Kept in All Assets', 'success')
  } catch (error: any) {
    addToast(error.response?.data?.detail || 'Could not keep result', 'error')
  }
}

// The omnibox hands off asset clicks as ?slideshow=<mediaId>&sset=prompt|visual
// so the slideshow opens INLINE here (content area only — the sidebar stays
// visible; only 'f' fullscreen mode covers it) within the matching flavor's
// result set. The param is consumed into a pending ref and only opened once
// results for the CURRENT query have landed — the param watcher can fire
// before the q watcher's search starts.
const pendingSlideshow = ref<{ id: number; set: 'prompt' | 'visual' } | null>(null)
const lastLoadedQuery = ref<string | null>(null)

function consumeSlideshowParam() {
  const idParam = route.query.slideshow
  if (idParam) {
    const setParam = String(route.query.sset || 'prompt')
    const restQuery = { ...route.query }
    delete restQuery.slideshow
    delete restQuery.sset
    router.replace({ query: restQuery })
    const id = parseInt(String(Array.isArray(idParam) ? idParam[0] : idParam), 10)
    if (!isNaN(id)) {
      pendingSlideshow.value = { id, set: setParam === 'visual' ? 'visual' : 'prompt' }
    }
  }
  if (!pendingSlideshow.value) return
  if (lastLoadedQuery.value !== q.value) return // results not in yet; retried after runSearch
  const { id, set } = pendingSlideshow.value
  pendingSlideshow.value = null
  const list = set === 'visual' ? visualResults.value : promptResults.value
  const index = list.findIndex(m => m.id === id)
  if (index !== -1) {
    void openMediaSlideshow(set, index)
    return
  }
  // The clicked asset isn't in this page's window (results shifted between
  // the omnibox's fetch and ours) — open exactly that item rather than
  // silently showing a different one.
  void openSingleItemSlideshow(id)
}

watch(() => route.query.slideshow, (value) => {
  if (value) consumeSlideshowParam()
})

async function ensureToolNames() {
  if (toolById.value.size > 0) return
  try {
    const { tools } = await fetchProvidersAndTools()
    toolById.value = new Map(tools.map(t => [t.full_tool_id, t]))
  } catch {}
}

watch([q, scopeProjectId, flowsEnabled], () => {
  lastLoadedQuery.value = ''
  void runSearch()
  void loadScopeProjectName()
}, { immediate: true })
onActivated(runSearch) // KeepAlive: refresh when returning to a cached instance

// A shown picture got a new version. Leaving the editor saves in the
// background, so that often lands while the results are read, or just after.
let onScreen = true
onActivated(() => { onScreen = true })
onDeactivated(() => { onScreen = false })
function showsAsset(assetId: number) {
  return [...promptResults.value, ...visualResults.value].some(media => assetIdOf(media) === assetId)
    || !!entityResults.value?.collections.some(hit => hit.preview_items?.some(item => item.asset_id === assetId))
}
onBeforeUnmount(useWebSocket().on('asset_current_revision_changed', (data: any) => {
  if (onScreen && (loading.value || showsAsset(Number(data?.asset_id)))) void runSearch()
}))

async function loadScopeProjectName() {
  const id = scopeProjectId.value
  if (id == null) {
    scopeProjectName.value = ''
    return
  }
  try {
    const project = await getProject(id)
    scopeProjectName.value = project?.name || ''
  } catch {
    scopeProjectName.value = ''
  }
}

// Result kinds are a closed enum; query text is never tracked.
function trackResultOpened(kind: string) {
  track('search_result_opened', {
    kind,
    surface: 'page',
    scoped: scopeProjectId.value != null,
  }, 'feature')
}

function open(kind: SearchResultKind, result: any) {
  trackResultOpened(kind)
  openSearchResult(router, kind, result, scopeProjectId.value)
}

function openAssetFromGrid(section: AssetSection, index: number) {
  trackResultOpened('asset')
  // Sections are a presentation split; the slideshow runs over the whole
  // result list so arrow keys walk every match.
  const list = section.set === 'visual' ? visualResults.value : promptResults.value
  const media = section.items[index]
  const listIndex = list.findIndex(m => m.id === media.id)
  void openMediaSlideshow(section.set, listIndex === -1 ? 0 : listIndex)
}

// ==================== Entity context menu (chats/flows/collections only) ====================

type ManagedKind = 'chat' | 'flow' | 'collection'

function sectionListFor(kind: ManagedKind): EntitySearchHit[] | null {
  const e = entityResults.value
  if (!e) return null
  if (kind === 'chat') return e.chats
  if (kind === 'flow') return e.flows
  if (kind === 'collection') return e.collections
  return null
}

function handleEntityContextMenu(event: MouseEvent, kind: SearchResultKind, hit: EntitySearchHit) {
  if (kind !== 'chat' && kind !== 'flow' && kind !== 'collection') return
  entityContextMenu.show({
    event,
    entityType: kind as EntityType,
    entityId: Number(hit.id),
    entityName: hit.name || 'Untitled',
    projectId: hit.project_id ?? null,
    isSelected: false,
    selectedCount: 0,
  })
}

function handleContextMenuOpen(entityType: string, entityId: number) {
  if (entityType === 'chat') router.push({ name: 'chat', params: { id: entityId } })
  else if (entityType === 'flow') router.push({ name: 'flow', params: { id: String(entityId) } })
  else if (entityType === 'collection') router.push({ name: 'collection-detail', params: { id: entityId } })
}

function handleContextMenuRename(entityType: string, entityId: number) {
  if (entityType === 'chat') router.push({ name: 'chat', params: { id: entityId }, query: { rename: '1' } })
  else if (entityType === 'flow') router.push({ name: 'flow', params: { id: String(entityId) }, query: { rename: '1' } })
  else if (entityType === 'collection') router.push({ name: 'collection-detail', params: { id: entityId }, query: { rename: '1' } })
}

const moveEntityToProject = useEntityMove()
async function handleContextMenuMoveToProject(entityType: string, entityId: number, projectId: number | null) {
  if (entityType !== 'collection' && entityType !== 'flow' && entityType !== 'chat') return
  if (await moveEntityToProject(entityType, entityId, projectId)) await runSearch()
}

async function callEntityDelete(kind: ManagedKind, id: number) {
  if (kind === 'collection') {
    await deleteCollection(id)
  } else if (kind === 'flow') {
    await deleteFlow(id)
  } else {
    const response = await fetch(`/api/chats/${id}`, { method: 'DELETE' })
    if (!response.ok) throw new Error('delete failed')
  }
}

async function callEntityRestore(kind: ManagedKind, id: number) {
  if (kind === 'collection') {
    await restoreCollection(id)
  } else if (kind === 'flow') {
    await restoreFlow(id)
  } else {
    const response = await fetch(`/api/chats/${id}/restore`, { method: 'POST' })
    if (!response.ok) throw new Error('restore failed')
  }
}

async function handleContextMenuDelete(entityType: string, entityId: number) {
  if (entityType !== 'chat' && entityType !== 'flow' && entityType !== 'collection') return
  const kind = entityType as ManagedKind
  const list = sectionListFor(kind)
  if (!list) return
  const idx = list.findIndex(h => h.id === entityId)
  if (idx === -1) return
  const removed = list[idx]
  list.splice(idx, 1)

  try {
    await callEntityDelete(kind, entityId)
  } catch (err) {
    console.error(`Failed to delete ${kind}:`, err)
    const cur = sectionListFor(kind)
    if (cur && !cur.find(h => h.id === entityId)) cur.splice(idx, 0, removed)
    addToast(`Failed to delete ${kind}`, 'error', 5000)
    return
  }

  addToast(`Deleted 1 ${kind}`, 'info', 5000, {
    label: 'Undo',
    onClick: async () => {
      const cur = sectionListFor(kind)
      if (cur && !cur.find(h => h.id === entityId)) cur.splice(idx, 0, removed)
      try {
        await callEntityRestore(kind, entityId)
      } catch (err) {
        console.error(`Failed to restore ${kind}:`, err)
        const after = sectionListFor(kind)
        if (after) {
          const i = after.findIndex(h => h.id === entityId)
          if (i !== -1) after.splice(i, 1)
        }
        addToast(`Failed to restore ${kind}`, 'error', 5000)
      }
    }
  })
}

async function openMediaSlideshow(set: 'prompt' | 'visual', index: number) {
  const list = set === 'visual' ? visualResults.value : promptResults.value
  try {
    const items = [...list]
    enterSlideshow({
      totalCount: items.length,
      startIndex: index,
      pageProvider: async (pageNumber: number, pageSize: number) => {
        const start = pageNumber * pageSize
        return items.slice(start, start + pageSize)
      },
    })
  } catch (err) {
    console.error('[SearchResultsView] Failed to open slideshow:', err)
  }
}

async function openSingleItemSlideshow(assetId: number) {
  try {
    const item = await getAssetBrowserItem(assetId)
    if (!item) return
    enterSlideshow({
      totalCount: 1,
      startIndex: 0,
      pageProvider: async () => [item],
    })
  } catch (err) {
    console.error('[SearchResultsView] Failed to open slideshow item:', err)
  }
}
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
