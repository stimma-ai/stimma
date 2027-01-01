import { flowsEnabled } from './useExperimentalFlows'
import { ref } from 'vue'
import type { Router } from 'vue-router'
import { useProvidersApi, type ProviderToolSummary } from './useProvidersApi'
import { frecencyFor } from './useRecentEntities'
import { useWorkspaceTabs, toolInstanceRoute, type WorkspaceTab } from './useWorkspaceTabs'
import { getMediaType, type MediaType } from '../utils/mediaTypes'

/**
 * Shared search logic for the global search omnibox and the /search page.
 *
 * Entity names (chats/flows/collections/projects/presets) are matched by the
 * backend at GET /api/search. Tools are matched client-side from the cached
 * catalog. Assets come in TWO flavors, reflecting the app's duality:
 * TEXT matches (every query token must start a word in the asset's title,
 * prompt, prompt as typed, or type word such as "package" or "svg") and VISUAL
 * matches (CLIP text-to-image similarity). Captions are dead —
 * search never touches the caption path.
 */

export interface SearchMediaRef {
  asset_id?: number | null // collection previews only
  media_id: number
  file_hash: string | null
}

export interface EntitySearchHit {
  id: number
  name: string
  updated_at: string | null
  project_id: number | null
  tool_id: string | null // presets only
  thumbnail?: SearchMediaRef | null // chats: latest generated media
  preview_items?: SearchMediaRef[] | null // collections: mosaic preview
}

export interface EntitySearchResults {
  query: string
  chats: EntitySearchHit[]
  flows: EntitySearchHit[]
  collections: EntitySearchHit[]
  projects: EntitySearchHit[]
  presets: EntitySearchHit[]
}

export interface MediaSearchHit {
  id: number
  file_hash: string
  file_format: string
  [key: string]: any
}

// --- Asset grouping -------------------------------------------------------
//
// A brand kit and a PNG are not the same kind of result, so asset matches
// are presented one group per media type. Titled deliverables (packages,
// layouts, sets, grids, sprites) render as named rows; raw media (images,
// videos, SVG, audio, text) render as thumbnail strips. Order is
// deliverables first: they are rarer and more deliberate than loose images.

export interface AssetGroup {
  type: MediaType
  /** Section heading, e.g. "Packages". */
  label: string
  /** Browse filter key for "View all", e.g. "packages". */
  filterKey: string
  /** Named rows (title + age) rather than a thumbnail strip. */
  titled: boolean
  items: MediaSearchHit[]
  /** True match count for the type, independent of how many items were fetched. */
  total: number
}

const ASSET_GROUP_ORDER: Array<Omit<AssetGroup, 'items'>> = [
  { type: 'package', label: 'Packages', filterKey: 'packages', titled: true },
  { type: 'element', label: 'Elements', filterKey: 'elements', titled: true },
  { type: 'layout', label: 'Layouts', filterKey: 'layouts', titled: true },
  { type: 'set', label: 'Sets', filterKey: 'sets', titled: true },
  { type: 'grid', label: 'Grids', filterKey: 'grids', titled: true },
  { type: 'sprite', label: 'Sprites', filterKey: 'sprites', titled: true },
  { type: 'vector', label: 'SVG', filterKey: 'vectors', titled: false },
  { type: 'image', label: 'Images', filterKey: 'images', titled: false },
  { type: 'video', label: 'Videos', filterKey: 'videos', titled: false },
  { type: 'audio', label: 'Audio', filterKey: 'audio', titled: false },
  { type: 'text', label: 'Text', filterKey: 'text', titled: false },
]

export function groupAssetHits(items: MediaSearchHit[]): AssetGroup[] {
  const byType = new Map<MediaType, MediaSearchHit[]>()
  for (const item of items) {
    const type = getMediaType(item as any)
    if (!byType.has(type)) byType.set(type, [])
    byType.get(type)!.push(item)
  }
  return ASSET_GROUP_ORDER
    .filter(group => byType.has(group.type))
    .map(group => ({ ...group, items: byType.get(group.type)!, total: byType.get(group.type)!.length }))
}

/** Display name for a titled asset; falls back to the filename sans extension. */
export function assetDisplayTitle(item: MediaSearchHit): string {
  const title = item.asset_title || item.title
  if (title) return String(title)
  const name = String(item.original_filename || '')
  return name.replace(/\.(stimmapackage|stimmalayout|stimmaset\.json|stimmagrid\.json|stimmasprite\.json)$/i, '') || 'Untitled'
}

const EMPTY_ENTITY_RESULTS: EntitySearchResults = {
  query: '',
  chats: [],
  flows: [],
  collections: [],
  projects: [],
  presets: [],
}

// --- Omnibox focus bus (Cmd+K in App.vue → the TopBar search field) ---

const focusRequests = ref(0)

export function requestGlobalSearchFocus() {
  focusRequests.value++
}

export function useGlobalSearchFocusSignal() {
  return focusRequests
}

// --- Matching helpers ---

/** Lowercase and strip separators so "flux2" matches "Flux.2". */
function normalizeForMatch(s: string): string {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, '')
}

/**
 * Token match: every whitespace-separated query token must appear in the
 * normalized name, in any order ("flux2 pro" matches "Flux.2 Space Pro").
 * Mirrors the backend's /api/search semantics.
 */
function rankNameMatches<T>(
  items: T[],
  q: string,
  nameOf: (item: T) => string,
  tieBreak: (item: T) => number,
  limit: number,
): T[] {
  const tokens = q.split(/\s+/).map(normalizeForMatch).filter(Boolean)
  if (tokens.length === 0) return []
  const joined = tokens.join('')
  const scored: Array<{ item: T; prefix: number; contiguous: number; tie: number }> = []
  for (const item of items) {
    const name = normalizeForMatch(nameOf(item))
    if (!tokens.every(t => name.includes(t))) continue
    scored.push({
      item,
      prefix: name.startsWith(joined) ? 0 : 1,
      contiguous: name.includes(joined) ? 0 : 1,
      tie: tieBreak(item),
    })
  }
  return scored
    .sort((a, b) => a.prefix - b.prefix || a.contiguous - b.contiguous || b.tie - a.tie)
    .slice(0, limit)
    .map(m => m.item)
}

export function useGlobalSearch() {
  const { fetchProvidersAndTools } = useProvidersApi()

  async function searchEntities(q: string, limit = 8, projectId?: number | null, signal?: AbortSignal): Promise<EntitySearchResults> {
    if (!q.trim()) return { ...EMPTY_ENTITY_RESULTS }
    const params = new URLSearchParams({ q, limit: String(limit) })
    if (projectId != null) params.set('project_id', String(projectId))
    const response = await fetch(`/api/search?${params}`, { signal })
    if (!response.ok) throw new Error(`Search failed: ${response.status}`)
    const results = await response.json()
    return { ...results, flows: flowsEnabled.value ? results.flows : [] }
  }

  /**
   * Match tools from the cached provider catalog, frecency-boosted. Tokens
   * match across name AND provider ("ltx comfy" → LTX tools on ComfyUI —
   * both are visible on the result row, so both are fair game).
   */
  async function searchTools(q: string, limit = 6, signal?: AbortSignal): Promise<ProviderToolSummary[]> {
    if (!q.trim()) return []
    const { tools } = await fetchProvidersAndTools(false, { signal })
    return rankNameMatches(
      tools,
      q,
      t => `${t.name || ''} ${t.provider_name || ''}`,
      t => frecencyFor('tool', t.full_tool_id),
      limit,
    )
  }

  /**
   * Open tool-instance tabs matching the query (custom name AND tool name are
   * both fair game — a renamed "Hands" instance is findable either way).
   * Ranked by recency of activation. These are "switch to" results: they rank
   * above catalog tools, which are the open-fresh gesture.
   */
  function searchOpenToolInstances(q: string, limit = 5, projectId?: number | null): WorkspaceTab[] {
    if (!q.trim()) return []
    const { tabs } = useWorkspaceTabs()
    const instances = (tabs.value as WorkspaceTab[]).filter(t =>
      t.type === 'tool' && !!t.instanceId &&
      (projectId == null || (t.projectId ?? null) === projectId)
    )
    return rankNameMatches(
      instances,
      q,
      t => `${t.customName || ''} ${t.displayName || ''}`,
      t => t.lastActivatedAt ?? 0,
      limit,
    )
  }

  /** Assets whose title, prompt, or type word matches every query token. */
  async function searchMediaByPrompt(q: string, pageSize = 6, projectId?: number | null, signal?: AbortSignal): Promise<MediaSearchHit[]> {
    if (!q.trim()) return []
    const params = new URLSearchParams({
      prompt_query: q,
      page: '1',
      page_size: String(pageSize),
      sort_by: 'created_desc',
    })
    if (projectId != null) params.set('project_id', String(projectId))
    const response = await fetch(`/api/assets/browse?${params}`, { signal })
    if (!response.ok) throw new Error(`Search failed: ${response.status}`)
    const data = await response.json()
    return data.items || []
  }

  /**
   * Asset text matches grouped by media type, each group fetched on its own.
   *
   * Grouping a single recency-sorted page would hide any type whose matches
   * are all older than the page window, so the backend counts the whole
   * matching set per type and returns the first `maxGroups` present types
   * with their newest `perGroup` items. Recency only orders within a group.
   */
  async function searchAssetGroups(q: string, perGroup: number, maxGroups: number, projectId?: number | null, signal?: AbortSignal): Promise<AssetGroup[]> {
    if (!q.trim()) return []
    const params = new URLSearchParams({ q, per_group: String(perGroup), max_groups: String(maxGroups) })
    if (projectId != null) params.set('project_id', String(projectId))
    const response = await fetch(`/api/assets/search-groups?${params}`, { signal })
    if (!response.ok) throw new Error(`Search failed: ${response.status}`)
    const payload = await response.json()
    const groups: AssetGroup[] = []
    for (const entry of payload.groups || []) {
      const meta = ASSET_GROUP_ORDER.find(group => group.filterKey === entry.type)
      if (!meta || !entry.items?.length) continue
      groups.push({ ...meta, items: entry.items, total: entry.total ?? entry.items.length })
    }
    return groups
  }

  /** Assets that VISUALLY match the query via CLIP text-to-image similarity. */
  async function searchMediaVisual(q: string, pageSize = 6, projectId?: number | null, signal?: AbortSignal): Promise<MediaSearchHit[]> {
    if (!q.trim()) return []
    const params = new URLSearchParams({
      similar_to_text: q,
      similarity_cutoff: 'auto',
      page: '1',
      page_size: String(pageSize),
    })
    if (projectId != null) params.set('project_id', String(projectId))
    const response = await fetch(`/api/assets/browse?${params}`, { signal })
    if (!response.ok) throw new Error(`Search failed: ${response.status}`)
    const data = await response.json()
    return data.items || []
  }

  return { searchEntities, searchTools, searchOpenToolInstances, searchMediaByPrompt, searchAssetGroups, searchMediaVisual }
}

// --- Navigation ---

export type SearchResultKind =
  | 'tool' | 'chat' | 'flow' | 'collection' | 'project' | 'preset'

/**
 * Navigate to a search result. Workspace-tab creation and recents recording
 * happen automatically via the sidebar's route watcher.
 *
 * `projectId` (scope chip): tools and presets open the PROJECT-SCOPED flavor
 * of the tool — its own instance with project presets/settings — by carrying
 * project_id on the route, same as the sidebar's project tool tabs. With no
 * chip the results are unscoped, so tools and presets open at the top level
 * (project_id=0) wherever the search started. Chats, collections, flows and
 * projects carry their own context: the router follows them into it.
 */
export function openSearchResult(
  router: Router,
  kind: SearchResultKind,
  result: { id?: number | string; tool_id?: string | null; full_tool_id?: string },
  projectId?: number | null,
  opts?: { forceNewInstance?: boolean },
) {
  const projectQuery = { project_id: projectId != null ? String(projectId) : '0' }
  switch (kind) {
    case 'tool': {
      const fullToolId = String(result.full_tool_id ?? result.id)
      if (opts?.forceNewInstance) {
        // Explicit open-fresh gesture (a catalog row in the omnibox results):
        // mint a new instance instead of letting the router guard focus the
        // most-recent open one.
        const { resolveToolInstance } = useWorkspaceTabs()
        const { instanceId } = resolveToolInstance(fullToolId, projectId ?? null, { forceNew: true })
        router.push(toolInstanceRoute(fullToolId, projectId ?? null, instanceId))
        break
      }
      router.push({
        name: 'tool',
        params: { fullToolId },
        query: { ...projectQuery },
      })
      break
    }
    case 'chat':
      router.push({ name: 'chat', params: { id: String(result.id) } })
      break
    case 'flow':
      router.push({ name: 'flow', params: { id: String(result.id) } })
      break
    case 'collection':
      router.push({ name: 'collection-detail', params: { id: String(result.id) } })
      break
    case 'project':
      router.push({ name: 'project-overview', params: { id: String(result.id) } })
      break
    case 'preset':
      // Opens the parent tool; ToolView applies the preset from the query.
      router.push({
        name: 'tool',
        params: { fullToolId: String(result.tool_id) },
        query: { preset_id: String(result.id), ...projectQuery },
      })
      break
  }
}

/**
 * Split a label into segments for match highlighting, honoring the loose
 * matcher: each query token's first occurrence in the NORMALIZED label is
 * highlighted, mapped back to original character positions ("flux2 pro"
 * highlights "Flux.2" and "Pro" in "Flux.2 Space Pro").
 */
export function matchSegments(label: string, q: string): Array<{ text: string; match: boolean }> {
  const tokens = q.split(/\s+/).map(normalizeForMatch).filter(Boolean)
  if (!label || tokens.length === 0) return [{ text: label, match: false }]

  // Normalized string with a map back to original indices.
  const normChars: string[] = []
  const origIndex: number[] = []
  for (let i = 0; i < label.length; i++) {
    const c = label[i].toLowerCase()
    if (/[a-z0-9]/.test(c)) {
      normChars.push(c)
      origIndex.push(i)
    }
  }
  const normalized = normChars.join('')

  const marked = new Array(label.length).fill(false)
  let any = false
  for (const token of tokens) {
    const at = normalized.indexOf(token)
    if (at === -1) continue
    any = true
    for (let j = at; j < at + token.length; j++) marked[origIndex[j]] = true
  }
  if (!any) return [{ text: label, match: false }]

  const segments: Array<{ text: string; match: boolean }> = []
  let start = 0
  for (let i = 1; i <= label.length; i++) {
    if (i === label.length || marked[i] !== marked[start]) {
      segments.push({ text: label.slice(start, i), match: marked[start] })
      start = i
    }
  }
  return segments
}
