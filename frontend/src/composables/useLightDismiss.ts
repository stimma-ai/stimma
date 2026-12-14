import { onMounted, onUnmounted } from 'vue'

type Inside = Element | null | undefined

export interface LightDismissOptions {
  /** Whether the menu is open right now. */
  isOpen: () => boolean
  /** Elements that count as part of the menu (the menu, its submenus, often its trigger). */
  inside: () => Inside[]
  /** Selector for other floating layers that belong to the menu, e.g. a picker it teleports. */
  insideSelector?: string
  /** Close the menu. */
  close: (event: PointerEvent) => void
}

// One swallowed click for the whole document, however many menus a press closes.
let swallowClick = false
let listeners = 0

function onPointerEnd() {
  // The click, if any, dispatches right after pointerup; drop the flag after it.
  if (swallowClick) setTimeout(() => { swallowClick = false }, 0)
}

function onClickCapture(event: MouseEvent) {
  if (!swallowClick) return
  swallowClick = false
  event.preventDefault()
  event.stopPropagation()
}

function onPointerDownReset() {
  swallowClick = false
}

function retain() {
  if (listeners++ > 0) return
  // Registered before any menu's own pointerdown listener, so it resets the
  // flag first on each press.
  document.addEventListener('pointerdown', onPointerDownReset, true)
  document.addEventListener('pointerup', onPointerEnd, true)
  document.addEventListener('pointercancel', onPointerEnd, true)
  document.addEventListener('click', onClickCapture, true)
}

function release() {
  if (--listeners > 0) return
  document.removeEventListener('pointerdown', onPointerDownReset, true)
  document.removeEventListener('pointerup', onPointerEnd, true)
  document.removeEventListener('pointercancel', onPointerEnd, true)
  document.removeEventListener('click', onClickCapture, true)
  swallowClick = false
}

/** True when `target` is inside one of the menu's elements. */
function isInsideMenu(target: EventTarget | null, inside: Inside[], insideSelector?: string): boolean {
  if (!(target instanceof Node)) return false
  if (inside.some(el => el?.contains(target))) return true
  if (!insideSelector) return false
  const el = target instanceof Element ? target : target.parentElement
  return !!el?.closest(insideSelector)
}

/**
 * Light dismiss for menus, dropdowns and popovers: a primary press outside
 * closes the menu and is used up, so the click doesn't also act on whatever
 * was under the pointer (open a slideshow, select a tile, press a button).
 * Listens in the capture phase, so elements that stop their clicks can't hide
 * the press from the menu. Any button closes; only a primary press is used up.
 */
export function useLightDismiss(options: LightDismissOptions) {
  function onPointerDown(event: PointerEvent) {
    if (!options.isOpen()) return
    if (isInsideMenu(event.target, options.inside(), options.insideSelector)) return
    options.close(event)
    // Only a primary press makes a click. A right-click still closes, and its
    // contextmenu can open the next menu where it landed.
    if (event.button === 0) swallowClick = true
  }

  onMounted(() => {
    retain()
    document.addEventListener('pointerdown', onPointerDown, true)
  })

  onUnmounted(() => {
    document.removeEventListener('pointerdown', onPointerDown, true)
    release()
  })
}
