import { computed } from 'vue'
import { isTouchHeld } from '../utils/longPress'

const DECIDE_PX = 10
/** Fine enough that a fast slide never jumps over a tile. */
const STEP_PX = 12

/**
 * While selecting, a finger sliding sideways across tiles picks them, or
 * unpicks them when it starts on a picked one. Vertical slides still scroll.
 * Bind `attrs` and `on` to the grid and mark each tile `data-slide-select="<id>"`.
 */
export function useSlideSelect(options: {
  active: () => boolean
  isSelected: (id: number) => boolean
  toggle: (id: number) => void
}) {
  let stroke: { id: number; x: number; y: number; picking: boolean | null } | null = null

  function paint(x: number, y: number) {
    const tile = document.elementFromPoint(x, y)?.closest<HTMLElement>('[data-slide-select]')
    const id = Number(tile?.dataset.slideSelect)
    if (tile && Number.isFinite(id) && options.isSelected(id) !== stroke!.picking) options.toggle(id)
  }

  // A slide short enough for the browser to call a tap must not also be one.
  const swallowClick = (event: MouseEvent) => { event.preventDefault(); event.stopImmediatePropagation() }
  const end = (event: PointerEvent) => {
    if (stroke?.id !== event.pointerId) return
    if (stroke.picking !== null) {
      window.addEventListener('click', swallowClick, true)
      setTimeout(() => window.removeEventListener('click', swallowClick, true), 50)
    }
    stroke = null
  }
  const on = {
    pointerdown(event: PointerEvent) {
      stroke = event.pointerType === 'touch' && event.isPrimary && options.active()
        ? { id: event.pointerId, x: event.clientX, y: event.clientY, picking: null }
        : null
    },
    pointermove(event: PointerEvent) {
      if (!stroke || stroke.id !== event.pointerId) return
      if (isTouchHeld()) { stroke = null; return }
      const dx = event.clientX - stroke.x
      const dy = event.clientY - stroke.y
      if (stroke.picking === null) {
        if (Math.abs(dx) < DECIDE_PX && Math.abs(dy) < DECIDE_PX) return
        const first = document.elementFromPoint(stroke.x, stroke.y)?.closest<HTMLElement>('[data-slide-select]')
        if (Math.abs(dy) > Math.abs(dx) || !first) { stroke = null; return }
        stroke.picking = !options.isSelected(Number(first.dataset.slideSelect))
      }
      const steps = Math.max(1, Math.ceil(Math.hypot(dx, dy) / STEP_PX))
      for (let i = 0; i <= steps; i++) paint(stroke.x + (dx * i) / steps, stroke.y + (dy * i) / steps)
      stroke.x = event.clientX
      stroke.y = event.clientY
    },
    pointerup: end,
    pointercancel: end,
  }

  // The app's drawer swipe and the browser's sideways pan stay out of it.
  const attrs = computed(() => options.active() ? { 'data-no-drawer-swipe': '', class: 'touch-pan-y' } : {})
  return { attrs, on }
}
