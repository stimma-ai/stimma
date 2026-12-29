import { ref, readonly, shallowRef, computed, watch, onMounted, onActivated, onDeactivated, onBeforeUnmount } from 'vue'

export interface MediaContextMenuState {
  visible: boolean
  x: number
  y: number
  bottomY?: number        // If set, anchor menu bottom to this y-coordinate instead of top
  mediaId?: number
  assetId?: number
  fileHash?: string
  mediaIds?: number[]     // All target IDs (for multi-selection)
  assetIds?: number[]     // Stable browser/organization identities
  selectedItems?: any[]   // Full item objects (for Send to Tool)
  inCollection?: boolean       // Whether viewing a collection section
  collectionSectionId?: number // The current collection section ID if viewing a collection section
  inProject?: boolean     // Whether viewing a project
  projectId?: number | null // The caller's project; null = explicit top level, omitted = active project
  memberOf?: ContainerMemberMenu | null // The item is shown as a member of a set, grid or built document
  onOpen?: () => void // Open the item, where a click on it does something else (an audio clip plays)
  onSelect?: () => void // Start selecting with this item (touch, which has no checkbox to hover)
  settle?: () => Promise<number | null> // Save what is changed on screen first; the media to share or export, null when it could not be saved
}

/**
 * The menu opened on a container member. Delete acts on the image, never on the
 * layout: the container's view decides what Delete means (onDelete), Remove from
 * set takes a linked member out of this set only, and a built document's parts
 * (contact sheet, sprite, package) have no delete at all.
 */
export interface ContainerMemberMenu {
  type: 'set' | 'grid' | 'sheet' | 'sprite' | 'package' | string
  embedded: boolean
  onDelete?: () => void
  onRemove?: () => void
}

// Singleton state for the context menu
const state = ref<MediaContextMenuState>({
  visible: false,
  x: 0,
  y: 0
})

export function useMediaContextMenu() {
  /**
   * Show the context menu for a media item.
   * Only requires mediaId - the menu component fetches additional info (isVideo, etc.)
   */
  function show(options: {
    event: MouseEvent
    mediaId?: number
    assetId?: number
    fileHash?: string
    mediaIds?: number[]
    assetIds?: number[]
    selectedItems?: any[]
    inCollection?: boolean
    collectionSectionId?: number
    inProject?: boolean
    projectId?: number | null
    memberOf?: ContainerMemberMenu | null
    onOpen?: () => void
    onSelect?: () => void
    settle?: MediaContextMenuState['settle']
  }) {
    const { event, mediaId, assetId, fileHash, mediaIds, assetIds, selectedItems, inCollection, collectionSectionId, inProject, projectId, memberOf, onOpen, onSelect, settle } = options

    // Prevent default browser context menu
    event.preventDefault()
    event.stopPropagation()

    // Store raw click coordinates - the component measures actual size and adjusts
    let x = event.clientX
    let y = event.clientY

    state.value = {
      visible: true,
      x,
      y,
      mediaId,
      assetId,
      fileHash,
      mediaIds: mediaIds || (mediaId ? [mediaId] : []),
      assetIds: assetIds || (assetId ? [assetId] : []),
      selectedItems: selectedItems || [],
      inCollection: inCollection || false,
      collectionSectionId,
      inProject: inProject || false,
      projectId,
      memberOf: memberOf || null,
      onOpen,
      onSelect,
      settle
    }
  }

  function hide() {
    state.value = {
      ...state.value,
      visible: false
    }
  }

  /**
   * Show the context menu at specific coordinates (programmatic trigger).
   * Used by the action bar's [...] button to show context menu above it.
   *
   * When bottomY is provided, the menu's bottom edge will be anchored to that
   * y-coordinate instead of positioning from the top.
   */
  function showAt(options: {
    x: number
    y?: number
    bottomY?: number
    mediaId?: number
    assetId?: number
    fileHash?: string
    mediaIds?: number[]
    assetIds?: number[]
    selectedItems?: any[]
    inCollection?: boolean
    collectionSectionId?: number
    inProject?: boolean
    projectId?: number | null
    onOpen?: () => void
    onSelect?: () => void
    settle?: MediaContextMenuState['settle']
  }) {
    const { x, y, bottomY, mediaId, assetId, fileHash, mediaIds, assetIds, selectedItems, inCollection, collectionSectionId, inProject, projectId, onOpen, onSelect, settle } = options

    state.value = {
      visible: true,
      x,
      y: y || 0,
      bottomY,
      mediaId,
      assetId,
      fileHash,
      mediaIds: mediaIds || (mediaId ? [mediaId] : []),
      assetIds: assetIds || (assetId ? [assetId] : []),
      selectedItems: selectedItems || [],
      inCollection: inCollection || false,
      collectionSectionId,
      inProject: inProject || false,
      projectId,
      onOpen,
      onSelect,
      settle
    }
  }

  function toggle(options: Parameters<typeof show>[0]) {
    if (state.value.visible && state.value.mediaId === options.mediaId) {
      hide()
    } else {
      show(options)
    }
  }

  return {
    state: readonly(state),
    show,
    showAt,
    hide,
    toggle
  }
}

// --- Hosts ------------------------------------------------------------------
//
// Several views mount <MediaContextMenu> (grids, tool views, slideshow, chat),
// and kept-alive views keep theirs mounted. The menu state is a singleton, so
// only one host may render it: the most recently mounted or activated one that
// is still active. Every other host renders nothing, so menus can't stack up in
// the document. Events from the menu (refresh, permanent-delete) go to every
// host, so each parent view still hears about changes it may need to show.

type HostEventName = 'refresh' | 'permanent-delete'

const hostStack = ref<symbol[]>([])
let hostEventSeq = 0
const hostEvent = shallowRef<{ seq: number; name: HostEventName; args: unknown[] } | null>(null)

export function useMediaContextMenuHost(onEvent: (name: HostEventName, ...args: unknown[]) => void) {
  const id = Symbol('mediaContextMenuHost')
  const claim = () => { hostStack.value = [...hostStack.value.filter(host => host !== id), id] }
  const release = () => { hostStack.value = hostStack.value.filter(host => host !== id) }
  const isRenderer = computed(() => hostStack.value[hostStack.value.length - 1] === id)
  onMounted(claim)
  // A view coming back never has a menu of its own open; one still showing
  // was opened on the view it replaces (that view may deactivate after this).
  onActivated(() => {
    if (state.value.visible) useMediaContextMenu().hide()
    claim()
  })
  // A menu open in a view being put away closes with it rather than passing
  // to the next host, where it would sit over a view it wasn't opened on.
  onDeactivated(() => {
    if (isRenderer.value) useMediaContextMenu().hide()
    release()
  })
  onBeforeUnmount(release)
  watch(hostEvent, (event) => { if (event) onEvent(event.name, ...event.args) })
  return { isRenderer }
}

export function broadcastMediaContextMenuEvent(name: HostEventName, ...args: unknown[]) {
  hostEvent.value = { seq: ++hostEventSeq, name, args }
}

// --- Actions a view adds ------------------------------------------------------
//
// A view can offer an action of its own on one media item it knows about (Tool View's
// "Use in your prompt" on an image it generated). The menu shows the action whenever it opens
// on that single item, from any place: a result tile, the stage, the slideshow. Like the
// hosts above, a kept-alive view's action applies only while that view is active.

export interface MediaMenuAction {
  label: string
  /** Run it; `at` is where the menu was, for anything the action opens. */
  run: (at: DOMRect) => void
}
type MediaMenuActionProvider = (mediaId: number) => MediaMenuAction | null

const actionProviders = ref<Array<{ id: symbol; provide: MediaMenuActionProvider }>>([])

export function useMediaMenuAction(provide: MediaMenuActionProvider) {
  const id = Symbol('mediaMenuAction')
  const claim = () => { actionProviders.value = [...actionProviders.value.filter(p => p.id !== id), { id, provide }] }
  const release = () => { actionProviders.value = actionProviders.value.filter(p => p.id !== id) }
  onMounted(claim)
  // A view coming back never has a menu of its own open; one still showing
  // was opened on the view it replaces (that view may deactivate after this).
  onActivated(() => {
    if (state.value.visible) useMediaContextMenu().hide()
    claim()
  })
  onDeactivated(release)
  onBeforeUnmount(release)
}

/** The actions views offer on this one item. */
export function mediaMenuActions(mediaId: number | undefined): MediaMenuAction[] {
  if (mediaId == null) return []
  return actionProviders.value.map(p => p.provide(mediaId)).filter((a): a is MediaMenuAction => !!a)
}
