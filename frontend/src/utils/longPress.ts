/**
 * Touch press-and-hold.
 *
 * On library media (a draggable inside `[data-touch-drag]`) a hold picks the
 * item up: let go for its menu, move to drag it (utils/touchDrag). Nothing
 * opens while the finger is down, so a menu never covers the drop targets.
 *
 * Everywhere else a hold opens the right-click menu at once: iOS Safari never
 * fires `contextmenu` for touch and Android only sometimes, so a synthetic one
 * is dispatched at the touch point. The native one Android may add is
 * swallowed so a menu never opens twice, and so is the click that follows the
 * release, so the row under the finger does not also activate.
 */
import { useViewport } from '../composables/useViewport'
import { cancelTouchDrag, dropTouchDrag, moveTouchDrag, startTouchDrag } from './touchDrag'

const LONG_PRESS_MS = 450
const MOVE_TOLERANCE_PX = 10

let timer: number | null = null
let startX = 0
let startY = 0
let target: EventTarget | null = null
let fired = false

/** The media under this touch, while it can still be, or has been, picked up. */
let source: Element | null = null
let held = false
let dragging = false
let handingOver = false

function clear() {
  if (timer !== null) { window.clearTimeout(timer); timer = null }
}

/** True from the moment a hold picks media up until the finger leaves. */
export function isTouchHeld(): boolean {
  return held
}

function mediaSource(el: Element | null): Element | null {
  if (el?.closest?.('input, textarea, select')) return null
  const draggable = el?.closest?.('[draggable="true"]')
  return draggable?.closest('[data-touch-drag]') ? draggable : null
}

function openMenu(at: EventTarget) {
  const ev = new MouseEvent('contextmenu', {
    bubbles: true, cancelable: true, clientX: startX, clientY: startY, button: 2,
  })
  ;(ev as unknown as { stimmaSynthetic: boolean }).stimmaSynthetic = true
  at.dispatchEvent(ev)
}

function buzz() {
  try { navigator.vibrate?.(10) } catch { /* no haptics */ }
}

function pickUp() {
  clear()
  if (!source || !target) return
  held = true
  source.closest('[data-touch-drag]')?.setAttribute('data-touch-held', '')
  // Swipes, pans and drawers that were watching this touch let go of it.
  handingOver = true
  target.dispatchEvent(new TouchEvent('touchcancel', { bubbles: true }))
  handingOver = false
  buzz()
}

function release() {
  clear()
  target?.removeEventListener('touchmove', onDetachedMove as EventListener)
  target?.removeEventListener('touchend', onDetachedEnd as EventListener)
  target?.removeEventListener('touchcancel', onDetachedCancel as EventListener)
  for (const el of document.querySelectorAll('[data-touch-held]')) el.removeAttribute('data-touch-held')
  source = null
  held = false
  dragging = false
}

function onTouchStart(e: TouchEvent) {
  if (dragging) cancelTouchDrag()
  release()
  fired = false
  const el = e.target as Element | null
  // Editing canvases own sustained touches as strokes and handle drags.
  if (el?.closest?.('[data-disable-long-press]')) return
  if (e.touches.length !== 1) return
  const t = e.touches[0]
  startX = t.clientX; startY = t.clientY; target = e.target
  source = mediaSource(el)
  if (source) {
    // A touch keeps reporting to the element it began on. If a refresh takes
    // that element off the page, these keep the drag alive.
    target?.addEventListener('touchmove', onDetachedMove as EventListener, { passive: false })
    target?.addEventListener('touchend', onDetachedEnd as EventListener, { passive: false })
    target?.addEventListener('touchcancel', onDetachedCancel as EventListener)
  }
  timer = window.setTimeout(() => {
    timer = null
    if (!target) return
    if (source) { pickUp(); return }
    fired = true
    openMenu(target)
    buzz()
  }, LONG_PRESS_MS)
}

function claim(e: TouchEvent) {
  if (e.cancelable) e.preventDefault()
  e.stopImmediatePropagation()
}

function onTouchMove(e: TouchEvent) {
  const t = e.touches[0]
  if (!t) return
  const moved = Math.abs(t.clientX - startX) > MOVE_TOLERANCE_PX || Math.abs(t.clientY - startY) > MOVE_TOLERANCE_PX
  if (!held) {
    if (moved) { clear(); source = null }
    return
  }
  claim(e)
  if (dragging) moveTouchDrag(t.clientX, t.clientY)
  else if (moved && source) {
    dragging = startTouchDrag(source, t.clientX, t.clientY)
    // Nothing to carry: the hold is spent, and letting go opens nothing.
    if (!dragging) source = null
  }
}

function onTouchEnd(e: TouchEvent) {
  if (!held) { release(); return }
  claim(e)
  const menuAt = !dragging && source ? target : null
  if (dragging) dropTouchDrag()
  release()
  if (menuAt) openMenu(menuAt)
}

function onTouchCancel() {
  if (handingOver) return
  if (dragging) cancelTouchDrag()
  release()
}

const detached = () => !(target as Node | null)?.isConnected
function onDetachedMove(e: TouchEvent) { if (detached()) onTouchMove(e) }
function onDetachedEnd(e: TouchEvent) { if (detached()) onTouchEnd(e) }
function onDetachedCancel() { if (detached()) onTouchCancel() }

function onContextMenu(e: MouseEvent) {
  if ((e as unknown as { stimmaSynthetic?: boolean }).stimmaSynthetic) return
  // Native long-press contextmenu (Android). On media it can only mean the
  // hold; elsewhere ours already opened the menu.
  if (source || held) {
    e.preventDefault()
    e.stopImmediatePropagation()
    if (!held) pickUp()
    return
  }
  if (fired) { e.preventDefault(); e.stopImmediatePropagation() }
}

// The browser's own finger drag would cancel the touch and show its own picture.
function onNativeDragStart(e: DragEvent) {
  if (e.isTrusted && (source || held)) { e.preventDefault(); e.stopImmediatePropagation() }
}

function onClick(e: MouseEvent) {
  if (fired) { fired = false; e.preventDefault(); e.stopImmediatePropagation() }
}

// A phone has no hover: every mouseenter/mouseover the browser synthesises
// after a tap is noise, and the app's hover-driven UI (submenus that open on
// mouseenter, hover-revealed controls) must never react to it. Swallowed at
// the capture phase so element listeners never see them.
function onCompatHover(e: Event) {
  e.stopImmediatePropagation()
}

export function installLongPressContextMenu() {
  if (typeof window === 'undefined') return
  if (!useViewport().isCoarsePointer.value) return
  document.addEventListener('touchstart', onTouchStart, { passive: true, capture: true })
  // Not passive: once an item is picked up the page must not scroll under it,
  // and browsers only honour that from a listener present before the touch.
  document.addEventListener('touchmove', onTouchMove, { passive: false, capture: true })
  document.addEventListener('touchend', onTouchEnd, { passive: false, capture: true })
  document.addEventListener('touchcancel', onTouchCancel, { passive: true, capture: true })
  document.addEventListener('contextmenu', onContextMenu, true)
  document.addEventListener('dragstart', onNativeDragStart, true)
  document.addEventListener('click', onClick, true)
  for (const type of ['mousemove', 'mouseover', 'mouseenter', 'pointerover', 'pointerenter']) {
    document.addEventListener(type, onCompatHover, true)
  }
}
