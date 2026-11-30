import { computed, onBeforeUnmount, ref } from 'vue'

// Holding the "skip Trash" modifier turns a Trash action into a permanent
// delete. Ctrl on Windows and Linux. On macOS a Ctrl-click is a right-click,
// so Option takes its place there, as in Finder's menus.
export const IS_MAC = typeof navigator !== 'undefined' && /Mac/i.test(navigator.platform || navigator.userAgent || '')

export const PERMANENT_DELETE_KEY_LABEL = IS_MAC ? 'Option' : 'Ctrl'

type ModifierEvent = Pick<KeyboardEvent, 'ctrlKey' | 'altKey' | 'metaKey' | 'shiftKey'>

/** True when an event carries the skip-Trash modifier (and nothing else). */
export function isPermanentDeleteEvent(event?: ModifierEvent | null): boolean {
  if (!event) return false
  if (event.metaKey || event.shiftKey) return false
  return IS_MAC ? event.altKey && !event.ctrlKey : event.ctrlKey && !event.altKey
}

// One listener set for the whole app. Touch-only devices never send these
// events, so nothing changes there.
const held = ref(false)
let listeners = 0

function sync(event: ModifierEvent) {
  held.value = isPermanentDeleteEvent(event)
}
// Key events are the authority. Boundary events that the browser fires after
// a layout change can report no modifiers while the key is still down, so a
// pointer event may only pick up a key pressed before the window had focus.
function syncFromPointer(event: ModifierEvent) {
  if (!held.value && isPermanentDeleteEvent(event)) held.value = true
}
function release() {
  held.value = false
}
function onVisibility() {
  if (document.visibilityState !== 'visible') release()
}

function attach() {
  if (listeners++ > 0 || typeof window === 'undefined') return
  window.addEventListener('keydown', sync, true)
  window.addEventListener('keyup', sync, true)
  window.addEventListener('pointermove', syncFromPointer, { capture: true, passive: true })
  window.addEventListener('blur', release)
  document.addEventListener('visibilitychange', onVisibility)
}

function detach() {
  if (--listeners > 0 || typeof window === 'undefined') return
  window.removeEventListener('keydown', sync, true)
  window.removeEventListener('keyup', sync, true)
  window.removeEventListener('pointermove', syncFromPointer, true)
  window.removeEventListener('blur', release)
  document.removeEventListener('visibilitychange', onVisibility)
  held.value = false
}

/**
 * Hover state for one Trash control. `armed` is true while the pointer is over
 * the control with the modifier held: the control should then show that a
 * click deletes permanently. Decide the action from the click event itself
 * with `isPermanentDeleteEvent`, so a stale hover can never turn a plain click
 * into a permanent delete.
 */
export function usePermanentDeleteHover() {
  attach()
  onBeforeUnmount(detach)
  const hovered = ref(false)
  const armed = computed(() => hovered.value && held.value)
  return {
    armed,
    hoverHandlers: {
      onPointerenter: () => { hovered.value = true },
      onPointerleave: () => { hovered.value = false },
    },
  }
}
