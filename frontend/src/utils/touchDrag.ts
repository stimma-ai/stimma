/**
 * Finger drags, replayed as the HTML drag events the app already handles.
 *
 * Browsers either don't start an HTML drag from a finger or start one the app
 * can't control, so utils/longPress owns the gesture and this module turns it
 * into dragstart / dragenter / dragover / drop / dragend. Every drag source and
 * drop target therefore behaves as it does under a mouse, with one code path.
 */

const MEDIA_TYPE = 'application/x-media-id'
/** A still finger keeps sending dragover, as a still mouse does. */
const OVER_INTERVAL_MS = 80
const SCROLL_EDGE_PX = 56
const SCROLL_MAX_PX = 14
/** The picture rides above the finger so the target under it stays visible. */
const GHOST_RISE_PX = 44

interface Session {
  source: Element
  data: DataTransfer
  ghost: HTMLElement | null
  over: Element | null
  accepted: boolean
  x: number
  y: number
  moved: boolean
  lastOver: number
  frame: number
}

let session: Session | null = null

function fire(type: string, target: Element | Document, s: Session, relatedTarget: Element | null = null): boolean {
  const event = new DragEvent(type, {
    bubbles: true,
    cancelable: type !== 'dragleave' && type !== 'dragend',
    composed: true,
    dataTransfer: s.data,
    clientX: s.x,
    clientY: s.y,
    relatedTarget,
  })
  target.dispatchEvent(event)
  return event.defaultPrevented
}

function placeGhost(s: Session) {
  if (!s.ghost) return
  s.ghost.style.transform = `translate(${s.x}px, ${s.y - GHOST_RISE_PX}px) translate(-50%, -50%)`
  s.ghost.style.opacity = s.accepted ? '1' : '0.75'
}

function updateTarget(s: Session) {
  const hit = document.elementFromPoint(s.x, s.y)
  if (hit !== s.over) {
    const previous = s.over
    s.over = hit
    if (hit) fire('dragenter', hit, s, previous)
    if (previous) fire('dragleave', previous, s, hit)
  }
  s.accepted = s.over ? fire('dragover', s.over, s) : false
  s.lastOver = performance.now()
  s.moved = false
  placeGhost(s)
}

/** Holding near the top or bottom of a list scrolls it. The list being dragged
 *  from stays put, and one that scrolls its own drags keeps doing so. */
function edgeScroll(s: Session): boolean {
  for (let el = s.over; el && el !== document.body; el = el.parentElement) {
    if (el.scrollHeight <= el.clientHeight + 1 || !/(auto|scroll)/.test(getComputedStyle(el).overflowY)) continue
    if (el.contains(s.source) || el.hasAttribute('data-own-drag-scroll')) return false
    const rect = el.getBoundingClientRect()
    const above = rect.top + SCROLL_EDGE_PX - s.y
    const below = s.y - (rect.bottom - SCROLL_EDGE_PX)
    const push = above > 0 ? -above : below > 0 ? below : 0
    if (!push) return false
    const before = el.scrollTop
    el.scrollTop += Math.sign(push) * Math.min(SCROLL_MAX_PX, Math.ceil(Math.abs(push) / 4))
    return el.scrollTop !== before
  }
  return false
}

function tick() {
  const s = session
  if (!s) return
  const scrolled = edgeScroll(s)
  if (s.moved || scrolled || performance.now() - s.lastOver >= OVER_INTERVAL_MS) updateTarget(s)
  if (session === s) s.frame = requestAnimationFrame(tick)
}

function finish(s: Session) {
  session = null
  cancelAnimationFrame(s.frame)
  s.ghost?.remove()
  fire('dragend', s.source, s)
  // A source that left the page still hears its own dragend; the app's
  // window-level listeners need one too.
  if (!s.source.isConnected) fire('dragend', document, s)
}

/** Start dragging `source`. False when it has no library media to carry. */
export function startTouchDrag(source: Element, x: number, y: number): boolean {
  const s: Session = {
    source, data: new DataTransfer(), ghost: null, over: null, accepted: false,
    x, y, moved: true, lastOver: 0, frame: 0,
  }
  // The source's own drag picture (thumbnail, count badge) becomes the ghost.
  Object.defineProperty(s.data, 'setDragImage', {
    value: (image: Element) => { s.ghost = image.cloneNode(true) as HTMLElement },
  })
  if (fire('dragstart', source, s) || !s.data.types.includes(MEDIA_TYPE)) {
    s.ghost = null
    finish(s)
    return false
  }
  if (s.ghost) {
    Object.assign(s.ghost.style, { top: '0', left: '0', zIndex: '9999', pointerEvents: 'none' })
    s.ghost.setAttribute('data-touch-drag-ghost', '')
    document.body.appendChild(s.ghost)
  }
  session = s
  updateTarget(s)
  s.frame = requestAnimationFrame(tick)
  return true
}

export function moveTouchDrag(x: number, y: number) {
  if (!session) return
  session.x = x
  session.y = y
  session.moved = true
  placeGhost(session)
}

export function dropTouchDrag() {
  const s = session
  if (!s) return
  updateTarget(s)
  if (s.over) fire(s.accepted ? 'drop' : 'dragleave', s.over, s)
  finish(s)
}

export function cancelTouchDrag() {
  const s = session
  if (!s) return
  if (s.over) fire('dragleave', s.over, s)
  finish(s)
}
