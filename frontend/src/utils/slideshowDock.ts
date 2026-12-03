// Where the slideshow control bar sits: docked as a full-length band on one
// edge of the viewing area, or floating (null) at its saved anchors.

export type DockEdge = 'top' | 'bottom' | 'left' | 'right'

const EDGES: readonly string[] = ['top', 'bottom', 'left', 'right']

// How close (px) the pointer must come to an edge of the viewing area while
// dragging for the bar to dock there.
export const DOCK_SNAP = 48

// The edge a profile starts with. `controlBarDock` is 'none' when floating.
// Profiles from before docking had an edge: those that dragged the bar (saved
// anchors) keep it floating; everyone else starts docked at the bottom.
export function initialDockEdge(settings: Record<string, unknown> | null | undefined): DockEdge | null {
  const saved = settings?.controlBarDock
  if (saved === 'none') return null
  if (typeof saved === 'string' && EDGES.includes(saved)) return saved as DockEdge
  return settings?.controlBarHorizontalEdge ? null : 'bottom'
}

// The edge zone the pointer is in, relative to the viewing area (x, y measured
// from its top-left; width and height exclude the sidebar and filmstrip).
// Top and bottom win at the corners.
export function dockZoneFor(x: number, y: number, width: number, height: number, snap = DOCK_SNAP): DockEdge | null {
  if (y < snap) return 'top'
  if (y > height - snap) return 'bottom'
  if (x < snap) return 'left'
  if (x > width - snap) return 'right'
  return null
}
