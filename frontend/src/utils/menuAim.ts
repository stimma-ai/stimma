// Pointer "aim" for cascading menus: while the pointer is travelling toward
// an open submenu, crossing other rows of its parent menu on the way must not
// switch or close that submenu. The test is the usual safe triangle: the
// pointer's recent position plus the submenu's near edge (padded above and
// below), and the pointer counts as aiming while it moves inside that cone.

export interface Point { x: number; y: number }
export interface Rect { left: number; right: number; top: number; bottom: number }

/** Extra height on the target edge, so a slightly off line still counts. */
const EDGE_TOLERANCE = 60

function cross(o: Point, a: Point, b: Point): number {
  return (a.x - o.x) * (b.y - o.y) - (a.y - o.y) * (b.x - o.x)
}

function inTriangle(p: Point, a: Point, b: Point, c: Point): boolean {
  const d1 = cross(a, b, p)
  const d2 = cross(b, c, p)
  const d3 = cross(c, a, p)
  const hasNeg = d1 < 0 || d2 < 0 || d3 < 0
  const hasPos = d1 > 0 || d2 > 0 || d3 > 0
  return !(hasNeg && hasPos)
}

/**
 * True when the move from `from` to `to` heads into `target`'s near edge.
 * The near edge is whichever vertical edge faces `from`.
 */
export function isAimingAt(from: Point, to: Point, target: Rect): boolean {
  if (from.x === to.x && from.y === to.y) return false
  // Already inside: nothing to aim for.
  if (to.x >= target.left && to.x <= target.right && to.y >= target.top && to.y <= target.bottom) return false
  const edgeX = from.x <= target.left ? target.left : from.x >= target.right ? target.right : null
  if (edgeX === null) return false
  // Moving away from the edge horizontally is never aiming.
  if (Math.abs(edgeX - to.x) >= Math.abs(edgeX - from.x)) return false
  const upper = { x: edgeX, y: target.top - EDGE_TOLERANCE }
  const lower = { x: edgeX, y: target.bottom + EDGE_TOLERANCE }
  return inTriangle(to, from, upper, lower)
}

/** How long a pointer may rest before it no longer counts as travelling. */
export const AIM_REST_MS = 120
/** How often a deferred hover re-checks while the pointer is still travelling. */
export const AIM_RECHECK_MS = 80

/**
 * Tracks recent pointer positions and answers whether the pointer is still
 * travelling toward a target rectangle.
 */
export function createMenuAim(now: () => number = () => Date.now()) {
  const history: Array<Point & { t: number }> = []

  function track(x: number, y: number) {
    history.push({ x, y, t: now() })
    if (history.length > 4) history.shift()
  }

  function last(): Point | null {
    return history.length ? history[history.length - 1] : null
  }

  function aimingAt(target: Rect | null | undefined): boolean {
    if (!target || history.length < 2) return false
    const to = history[history.length - 1]
    if (now() - to.t > AIM_REST_MS) return false
    return isAimingAt(history[0], to, target)
  }

  return { track, last, aimingAt }
}
