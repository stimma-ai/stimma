/**
 * What the compact header shows for the current route.
 *
 * Hub routes have fixed titles. Detail routes (a collection, a chat, a tool) call
 * `setCompactTitle()` once they know their entity's name; the header reads it
 * and App.vue clears it on every navigation so a stale title never survives a
 * route change. Views never render their own navigation chrome (DESIGN.md
 * §1.11) — this is the one channel they have into it.
 */
import { contextSection } from '../utils/workingContext'
import { computed, ref } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'

// A hub whose screen already says what it is carries no title: Home opens
// on its greeting, so the bar there is just Menu and Search.
const HUB_TITLES: Record<string, string> = {
  home: '',
  browse: 'Assets',
  search: 'Search',
  trash: 'Trash',
  'saved-view': 'Saved view',
  upload: 'Upload',
  collections: 'Collections',
  chats: 'Chats',
  workspace: 'Open',
  'all-tools': 'Tools',
  skills: 'Skills',
  flows: 'Flows',
  projects: 'Projects',
}

const DETAIL_FALLBACKS: Record<string, string> = {
  'collection-detail': 'Collection',
  chat: 'Chat',
  flow: 'Flow',
  tool: 'Tool',
  lineage: 'Lineage',
  'edit-image': 'Edit',
}

export type HubId = 'home' | 'library' | 'workspace' | 'chats'

/** Which hub a route belongs to. Detail routes light their parent hub. */
export function hubForRoute(name: unknown): HubId | null {
  switch (contextSection(name) || name) {
    case 'home': return 'home'
    case 'browse': case 'trash': case 'saved-view': case 'upload': return 'library'
    // Search belongs to no hub: it rides on whichever hub opened it.
    // Studio hub: tools, flows, collections, projects, and every detail of those.
    case 'workspace': case 'all-tools': case 'skills': case 'flows': case 'tool': case 'flow':
    case 'edit-image': case 'lineage': case 'projects':
    case 'collections': case 'collection-detail': return 'workspace'
    case 'chats': case 'chat': return 'chats'
    default:
      if (typeof name === 'string' && name.startsWith('project-')) return 'workspace'
      return null
  }
}

export const HUB_ROOTS: Record<HubId, string> = {
  home: '/home', library: '/browse', workspace: '/tools', chats: '/chats',
}

const routeTitle = ref<string>('')
const routeSubtitle = ref<string>('')
const routeSubtitleBrand = ref(false)
const titleAction = ref<(() => void) | null>(null)

/** `brandSubtitle` draws the subtitle in the Stimma Cloud treatment (a cloud tool's provider). */
export function setCompactTitle(title: string, subtitle = '', action: (() => void) | null = null, brandSubtitle = false) {
  titleAction.value = action
  routeTitle.value = title
  routeSubtitle.value = subtitle
  routeSubtitleBrand.value = brandSubtitle
}

export interface CompactAction { label: string; run: () => void }
const primaryAction = ref<CompactAction | null>(null)

/** A hub's one create action, rendered as the header's plus button. */
export function setCompactPrimaryAction(action: CompactAction | null) {
  primaryAction.value = action
}

export interface CompactMenuItem { label: string; run: () => void; destructive?: boolean }
const menuItems = ref<CompactMenuItem[]>([])

/** A detail screen's ⋯ menu (rename, delete, ...). Rendered by the header as a sheet. */
export function setCompactMenu(items: CompactMenuItem[]) {
  menuItems.value = items
}

/**
 * Which screen instance owns the header's action slot (`#compact-header-actions`).
 * KeepAlive keeps every tool instance mounted, so each claims the slot on
 * activation and releases it on deactivation; a teleport renders only while
 * its owner holds the claim, so the header can never carry two Run controls.
 */
export const compactHeaderOwner = ref<symbol | null>(null)

export function claimCompactHeader(token: symbol) {
  compactHeaderOwner.value = token
}

export function releaseCompactHeader(token: symbol) {
  if (compactHeaderOwner.value === token) compactHeaderOwner.value = null
}

export function clearCompactTitle() {
  routeTitle.value = ''
  routeSubtitle.value = ''
  routeSubtitleBrand.value = false
  titleAction.value = null
  primaryAction.value = null
  menuItems.value = []
}

export function useCompactChrome(route: RouteLocationNormalizedLoaded) {
  const surface = computed<'hub' | 'detail' | 'overlay'>(() => {
    const s = route.meta?.surface
    return s === 'detail' || s === 'overlay' ? s : 'hub'
  })
  const isHub = computed(() => surface.value === 'hub')
  const title = computed(() => {
    if (routeTitle.value) return routeTitle.value
    const name = typeof route.name === 'string' ? route.name : ''
    if (name in HUB_TITLES) return HUB_TITLES[name]
    if (DETAIL_FALLBACKS[name]) return DETAIL_FALLBACKS[name]
    if (name.startsWith('project-')) return 'Project'
    return 'Stimma'
  })
  const subtitle = computed(() => routeSubtitle.value)
  const subtitleBrand = computed(() => routeSubtitleBrand.value)
  return { surface, isHub, title, subtitle, subtitleBrand, titleAction, primaryAction, menuItems }
}
