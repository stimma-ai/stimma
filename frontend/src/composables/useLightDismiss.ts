import { onDeactivated, onMounted, onUnmounted } from 'vue'

type Inside = Element | null | undefined

export interface LightDismissOptions {
  /** Whether the menu is open right now. */
  isOpen: () => boolean
  /** Elements that count as part of the menu (the menu, its submenus, often its trigger). */
  inside: () => Inside[]
  /** Selector for other floating layers that belong to the menu, e.g. a picker it teleports. */
  insideSelector?: string
  /** Close the menu. No event when the menu's view is put away (a cached tab). */
  close: (event?: PointerEvent) => void
  /**
   * Whether a dismissing press is used up (default true). A popover that opens
   * on hover passes false, since the user never asked for it.
   */
  consume?: boolean | (() => boolean)
  /**
   * For a submenu: the menu it opened from. A press there closes the submenu
   * and still acts on the parent menu.
   */
  parent?: () => Inside
}

// The press that dismissed a menu, used up for the whole document however
// many menus it closes: its pointer and mouse events and its click.
let swallowPointer: number | null = null
let swallowClick = false
let listeners = 0
// Every mounted menu, to tell a press in a stacked layer from one outside.
const mountedMenus = new Set<LightDismissOptions>()
// Toasts float above everything and act on their own.
const OWN_LAYERS = '[data-toast-stack]'

function swallowPressEvent(event: PointerEvent | MouseEvent) {
  if (swallowPointer === null) return
  if ('pointerId' in event && event.pointerId !== swallowPointer) return
  event.stopPropagation()
  // No focus, text selection or native drag from the dismissing press.
  if (event.type === 'mousedown') event.preventDefault()
}

function onPointerEnd(event: PointerEvent) {
  if (event.pointerId !== swallowPointer) return
  event.stopPropagation()
  // The compat mouseup and the click dispatch right after pointerup; drop the
  // flags after them.
  setTimeout(() => { swallowPointer = null; swallowClick = false }, 0)
}

function onClickCapture(event: MouseEvent) {
  if (!swallowClick) return
  swallowClick = false
  event.preventDefault()
  event.stopPropagation()
}

function onPointerDownReset() {
  swallowPointer = null
  swallowClick = false
}

function retain() {
  if (listeners++ > 0) return
  // Registered before any menu's own pointerdown listener, so it resets the
  // flags first on each press.
  document.addEventListener('pointerdown', onPointerDownReset, true)
  document.addEventListener('mousedown', swallowPressEvent, true)
  document.addEventListener('mouseup', swallowPressEvent, true)
  document.addEventListener('pointerup', onPointerEnd, true)
  document.addEventListener('pointercancel', onPointerEnd, true)
  document.addEventListener('click', onClickCapture, true)
}

function release() {
  if (--listeners > 0) return
  document.removeEventListener('pointerdown', onPointerDownReset, true)
  document.removeEventListener('mousedown', swallowPressEvent, true)
  document.removeEventListener('mouseup', swallowPressEvent, true)
  document.removeEventListener('pointerup', onPointerEnd, true)
  document.removeEventListener('pointercancel', onPointerEnd, true)
  document.removeEventListener('click', onClickCapture, true)
  swallowPointer = null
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
 * closes the menu and is used up, so it doesn't also act on whatever was under
 * the pointer (open a slideshow, select a tile, start a brush stroke, press a
 * button). Listens in the capture phase, so elements that stop their events
 * can't hide the press from the menu. Any button closes; only a primary press
 * is used up, so a right-click can open the next menu where it landed.
 */
export function useLightDismiss(options: LightDismissOptions) {
  function onPointerDown(event: PointerEvent) {
    if (!options.isOpen()) return
    if (isInsideMenu(event.target, options.inside(), options.insideSelector)) return
    const inParent = isInsideMenu(event.target, [options.parent?.()])
    // A press in a layer stacked on this one (a dropdown or picker it opened,
    // often teleported) or in a toast leaves this menu open.
    if (!inParent && (isInsideMenu(event.target, [], OWN_LAYERS) || insideOtherOpenMenu(event.target))) return
    options.close(event)
    const consume = typeof options.consume === 'function' ? options.consume() : options.consume !== false
    if (event.button !== 0 || !consume || inParent) return
    swallowPointer = event.pointerId
    swallowClick = true
    event.stopPropagation()
  }

  function insideOtherOpenMenu(target: EventTarget | null) {
    for (const other of mountedMenus) {
      if (other === options || !other.isOpen()) continue
      if (isInsideMenu(target, other.inside(), other.insideSelector)) return true
    }
    return false
  }

  onMounted(() => {
    retain()
    mountedMenus.add(options)
    document.addEventListener('pointerdown', onPointerDown, true)
  })

  // A cached view keeps its listeners; an open menu there would eat a click
  // in whatever view replaced it.
  onDeactivated(() => {
    if (options.isOpen()) options.close()
  })

  onUnmounted(() => {
    document.removeEventListener('pointerdown', onPointerDown, true)
    mountedMenus.delete(options)
    release()
  })
}
