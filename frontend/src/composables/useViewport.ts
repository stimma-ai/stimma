/**
 * The single source of truth for "what kind of screen is this".
 *
 * Nothing else in the app may read window.innerWidth or evaluate a width /
 * pointer media query to make a layout decision (popover positioning math is
 * geometry, not a layout decision, and is fine). One place means one bug: the
 * compact chrome, the kit's touch behaviour and the phone acceptance lane all
 * agree on where the line is.
 *
 * Two questions, two values:
 *
 * `tier` answers "which chrome?" and is sticky on a native phone shell:
 *   compact  < 768px   phones, narrow split view      → drawer + compact header
 *   medium   768–1023  tablets, narrow windows        → sidebar collapses (later)
 *   wide     ≥ 1024    today's desktop layout
 *
 * `width` answers "how much room right now?" and is always live, because a
 * foldable changes it several times a minute without changing what it is.
 * The bands are Android's window size classes, which is what the same
 * hardware's own apps use:
 *   narrow   < 600px   phones, a folded foldable (Z Fold cover: 360)
 *   medium   600–839   an unfolded foldable (Z Fold inner: 752), iPad mini
 *                      portrait, half-screen splits
 *   wide     ≥ 840     tablets landscape, desktop
 *
 * "Roomy" (`isRoomy`) is compact chrome with medium-or-wider width: the
 * compact shell stays mounted (no remount on fold/unfold) and individual
 * surfaces open up inside it — a docked sidebar, side-by-side tool columns.
 * A wide band is not a tablet: the iPhone Duo's inner screen is 951×669 in
 * the phone shell. `fitsRailBesideDetail` (1100px and up) says whether a
 * detail screen still has a useful width with the sidebar docked beside it.
 *
 * `keyboardOpen` is true while the software keyboard covers part of the
 * window. iOS does not resize the page for the keyboard the way Android's
 * adjustResize does; it overlays it and pans the page. So the visible height
 * is mirrored onto <html> as `--app-height` and the compact shell sizes to
 * it, which gives both platforms the same "the window got shorter" model.
 *
 * On a desktop-sized window every flag is false and every code path is the
 * one that existed before mobile work started. That is the regression
 * guarantee for desktop: mobile behaviour is an additive branch desktop never
 * trips.
 *
 * Override for dev and tests: `?viewport=compact|medium|wide` and
 * `?pointer=coarse|fine` on the URL pin the values for the session so the
 * compact chrome can be exercised in a desktop window (and the phone lane can
 * force it without relying on emulation alone). `clearViewportOverride()`
 * returns to the live media queries.
 */
import { computed, readonly, ref } from 'vue'
import { isMobileShell } from '../desktop/mobileBridge.ts'

export type ViewportTier = 'compact' | 'medium' | 'wide'
export type ViewportWidth = 'narrow' | 'medium' | 'wide'
export type PointerKind = 'coarse' | 'fine'

const OVERRIDE_KEY = 'stimma-viewport-override'

const COMPACT_MAX = 767
const MEDIUM_MAX = 1023
const NARROW_MAX = 599
const MEDIUM_WIDTH_MAX = 839
const SHORT_MAX = 499
const DETAIL_RAIL_MIN = 1100
// The visible height has to drop by at least this much for it to be a keyboard
// and not a browser toolbar sliding away.
const KEYBOARD_MIN = 120
const TAP_TARGETS = 'input, textarea, select, button, a, label, [contenteditable], [role], [tabindex], [draggable="true"]'

const hasWindow = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
// A landscape phone is still a phone. Changing chrome tiers would destroy
// App's router/KeepAlive tree (and the slideshow that enabled rotation).
const nativePhone = hasWindow && isMobileShell()
  && Math.min(window.screen.width, window.screen.height) < 768

const compactQuery = hasWindow ? window.matchMedia(`(max-width: ${COMPACT_MAX}px)`) : null
const mediumQuery = hasWindow ? window.matchMedia(`(min-width: ${COMPACT_MAX + 1}px) and (max-width: ${MEDIUM_MAX}px)`) : null
const coarseQuery = hasWindow ? window.matchMedia('(pointer: coarse)') : null
const narrowQuery = hasWindow ? window.matchMedia(`(max-width: ${NARROW_MAX}px)`) : null
const mediumWidthQuery = hasWindow ? window.matchMedia(`(min-width: ${NARROW_MAX + 1}px) and (max-width: ${MEDIUM_WIDTH_MAX}px)`) : null
// A landscape phone: wide enough to be roomy, too short for docked extras.
const shortQuery = hasWindow ? window.matchMedia(`(max-height: ${SHORT_MAX}px)`) : null
const detailRailQuery = hasWindow ? window.matchMedia(`(min-width: ${DETAIL_RAIL_MIN}px)`) : null

const liveTier = ref<ViewportTier>(readTier())
const liveWidth = ref<ViewportWidth>(readWidth())
const livePointer = ref<PointerKind>(coarseQuery?.matches ? 'coarse' : 'fine')
const liveShort = ref(!!shortQuery?.matches)
const liveDetailRail = ref(!!detailRailQuery?.matches)
const liveKeyboard = ref(false)

interface Override { tier?: ViewportTier; pointer?: PointerKind; width?: ViewportWidth }
const override = ref<Override>(readOverride())

function readTier(): ViewportTier {
  if (nativePhone) return 'compact'
  if (compactQuery?.matches) return 'compact'
  if (mediumQuery?.matches) return 'medium'
  return 'wide'
}

function readWidth(): ViewportWidth {
  if (narrowQuery?.matches) return 'narrow'
  if (mediumWidthQuery?.matches) return 'medium'
  return 'wide'
}

function readOverride(): Override {
  if (!hasWindow) return {}
  const out: Override = {}
  try {
    const params = new URLSearchParams(window.location.search)
    const tier = params.get('viewport')
    const pointer = params.get('pointer')
    const width = params.get('width')
    if (tier === 'compact' || tier === 'medium' || tier === 'wide') out.tier = tier
    if (pointer === 'coarse' || pointer === 'fine') out.pointer = pointer
    if (width === 'narrow' || width === 'medium' || width === 'wide') out.width = width
    // `?viewport=compact` alone means a phone: pin the width band with it so
    // a desktop window exercising the phone lane does not come up roomy.
    if (out.tier === 'compact' && !out.width) out.width = 'narrow'
    if (out.tier || out.pointer || out.width) {
      window.sessionStorage.setItem(OVERRIDE_KEY, JSON.stringify(out))
      return out
    }
    const stored = window.sessionStorage.getItem(OVERRIDE_KEY)
    if (stored) return JSON.parse(stored) as Override
  } catch {
    // sessionStorage can be unavailable (privacy modes); live queries win.
  }
  return {}
}

if (hasWindow) {
  const refresh = () => { liveTier.value = readTier() }
  compactQuery?.addEventListener('change', refresh)
  mediumQuery?.addEventListener('change', refresh)
  coarseQuery?.addEventListener('change', (e) => { livePointer.value = e.matches ? 'coarse' : 'fine' })
  const refreshWidth = () => { liveWidth.value = readWidth() }
  narrowQuery?.addEventListener('change', refreshWidth)
  mediumWidthQuery?.addEventListener('change', refreshWidth)
  shortQuery?.addEventListener('change', refreshShort)
  detailRailQuery?.addEventListener('change', (e) => { liveDetailRail.value = e.matches })
  // A window that grew back (the keyboard closed) re-reads it once nothing is being typed.
  window.addEventListener?.('resize', refreshShort)
}

/**
 * The software keyboard shortens the window while a text field has focus. That is
 * not a short screen: re-laying out for one moves the field being typed in (the
 * docked agent leaves for the drawer), which drops focus and closes the keyboard
 * again. So the window only becomes short while nothing is being typed.
 */
function refreshShort() {
  const short = !!shortQuery?.matches
  if (short && !liveShort.value && editingText()) return
  liveShort.value = short
}

const NON_TEXT_INPUTS = new Set(['button', 'checkbox', 'color', 'file', 'image', 'radio', 'range', 'reset', 'submit'])
function editingText(): boolean {
  const el = typeof document !== 'undefined' ? document.activeElement as HTMLElement | null : null
  if (!el) return false
  if (el.isContentEditable || el.tagName === 'TEXTAREA') return true
  return el.tagName === 'INPUT' && !NON_TEXT_INPUTS.has((el as HTMLInputElement).type)
}

/**
 * Keyboard tracking. The tallest visible height seen at the current width is
 * the window without a keyboard; a text field with focus and a visible height
 * well under it means the keyboard is up. A width change (rotation, folding)
 * starts over.
 */
let fullHeight = 0
let fullWidth = 0
function visibleHeight(): number {
  return Math.round(window.visualViewport?.height ?? window.innerHeight)
}
function refreshKeyboard() {
  const h = visibleHeight()
  const w = window.innerWidth
  const editing = editingText()
  if (w !== fullWidth || !editing || h > fullHeight) {
    // Without a focused field the window is whatever it is now.
    fullWidth = w
    fullHeight = editing ? Math.max(h, fullHeight) : h
  }
  liveKeyboard.value = editing && h < fullHeight - KEYBOARD_MIN
  const root = document.documentElement
  root.style?.setProperty('--app-height', `${h}px`)
  root.toggleAttribute?.('data-keyboard', liveKeyboard.value)
  // iOS pans the whole page to bring a field above the keyboard. The shell is
  // already the visible height, so there is nothing to pan to: undo it.
  if (editing && (window.scrollY !== 0 || window.scrollX !== 0)) window.scrollTo?.(0, 0)
}

if (hasWindow) {
  window.visualViewport?.addEventListener('resize', refreshKeyboard)
  window.visualViewport?.addEventListener('scroll', refreshKeyboard)
  window.addEventListener?.('resize', refreshKeyboard)
  // Focus moves before the keyboard animates; blur may not resize at all when
  // focus jumps between two fields, so re-read after the move settles.
  document.addEventListener?.('focusin', () => requestAnimationFrame(refreshKeyboard))
  document.addEventListener?.('focusout', () => setTimeout(refreshKeyboard, 0))
  // The phone shell hides the keyboard's Done row, so a tap on empty space
  // (nothing that takes a tap itself) closes the keyboard.
  document.addEventListener?.('pointerup', (event) => {
    if (!liveKeyboard.value || !(event.target instanceof Element)) return
    if (event.target.closest(TAP_TARGETS)) return
    ;(document.activeElement as HTMLElement | null)?.blur?.()
  }, true)
  refreshKeyboard()
}

const tier = computed<ViewportTier>(() => override.value.tier ?? liveTier.value)
const width = computed<ViewportWidth>(() => override.value.width ?? liveWidth.value)
const pointer = computed<PointerKind>(() => override.value.pointer ?? livePointer.value)
const isCompact = computed(() => tier.value === 'compact')
const isMedium = computed(() => tier.value === 'medium')
const isWide = computed(() => tier.value === 'wide')
/** Compact chrome with room to spare: an unfolded foldable, a tablet in the phone shell. */
const isRoomy = computed(() => tier.value === 'compact' && width.value !== 'narrow')
const isCoarsePointer = computed(() => pointer.value === 'coarse')
/** Under 500px tall (a landscape phone): keep docked extras behind a button. The keyboard
    opening over a text field doesn't count (see refreshShort). */
const isShort = computed(() => liveShort.value)
/** A detail screen (tool, chat) keeps a useful width with the sidebar docked beside it. */
const fitsRailBesideDetail = computed(() => liveDetailRail.value)
/** The software keyboard is up over a text field. */
const keyboardOpen = computed(() => liveKeyboard.value)
/** Browsing a touch surface should never summon the software keyboard. */
const allowsAutofocus = computed(() => !isCompact.value && !isCoarsePointer.value)
const hasOverride = computed(() => !!(override.value.tier || override.value.pointer || override.value.width))

/** Mirror onto <html> so CSS and tests can hook the same truth. */
if (hasWindow) {
  const apply = () => {
    document.documentElement.setAttribute('data-viewport', tier.value)
    document.documentElement.setAttribute('data-width', width.value)
    document.documentElement.setAttribute('data-pointer', pointer.value)
  }
  apply()
  // Cheap manual watch: no Vue app context is guaranteed at module init.
  const q = [compactQuery, mediumQuery, coarseQuery, narrowQuery, mediumWidthQuery]
  q.forEach((m) => m?.addEventListener('change', () => queueMicrotask(apply)))
  ;(window as unknown as { __stimmaViewportApply?: () => void }).__stimmaViewportApply = apply
}

export function setViewportOverride(next: Override) {
  override.value = { ...next }
  if (hasWindow) {
    try { window.sessionStorage.setItem(OVERRIDE_KEY, JSON.stringify(override.value)) } catch { /* ignore */ }
    ;(window as unknown as { __stimmaViewportApply?: () => void }).__stimmaViewportApply?.()
  }
}

export function clearViewportOverride() {
  override.value = {}
  if (hasWindow) {
    try { window.sessionStorage.removeItem(OVERRIDE_KEY) } catch { /* ignore */ }
    ;(window as unknown as { __stimmaViewportApply?: () => void }).__stimmaViewportApply?.()
  }
}

export function useViewport() {
  return {
    tier: readonly(tier),
    width: readonly(width),
    pointer: readonly(pointer),
    isCompact,
    isMedium,
    isWide,
    isRoomy,
    isShort,
    fitsRailBesideDetail,
    keyboardOpen,
    isCoarsePointer,
    hasOverride,
    allowsAutofocus,
    setViewportOverride,
    clearViewportOverride,
  }
}
