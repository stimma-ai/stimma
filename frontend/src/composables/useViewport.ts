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
 * window. iOS overlays the keyboard instead of resizing the page the way
 * Android's adjustResize does; see "Keyboard tracking" for how a field stays
 * in view.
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
 *
 * Where the field is decides what moves, as in a native iOS app:
 * - In a scrolling area (tool controls, settings), the layout stays still and
 *   the keyboard covers the bottom of the screen. That area gets room under
 *   its content for the keyboard and scrolls just enough to keep the caret in
 *   view. Nothing resizes or reflows under the caret.
 * - Where scrolling can't bring it into view (a composer pinned to the bottom),
 *   the shell lifts instead: `--app-height` becomes the visible height and the
 *   compact shell sizes to it.
 * iOS pans the whole page to show the field; the shell undoes that pan.
 */
let fullHeight = 0
let fullWidth = 0
let lifted = false
const CARET_MARGIN = 16
// Scrolling areas given room for the keyboard: the element and its own bottom padding.
const padded = new Map<HTMLElement, string>()

function visibleHeight(): number {
  return Math.round(window.visualViewport?.height ?? window.innerHeight)
}
function visibleBottom(): number {
  const vv = window.visualViewport
  return vv ? (vv.offsetTop || 0) + vv.height : window.innerHeight
}

/** Where the caret is on screen: the selection in an editable, else the field itself. */
function caretRect(field: HTMLElement): { top: number, bottom: number } | null {
  if (field.isContentEditable) {
    const sel = document.getSelection?.()
    if (sel && sel.rangeCount && field.contains(sel.focusNode)) {
      const range = sel.getRangeAt(0).cloneRange()
      range.collapse(sel.anchorNode === sel.focusNode && sel.anchorOffset > sel.focusOffset)
      const rect = range.getClientRects?.()[0] ?? range.getBoundingClientRect()
      if (rect && (rect.height || rect.top)) return rect
      const node = sel.focusNode?.nodeType === 1 ? sel.focusNode as Element : sel.focusNode?.parentElement
      if (node) return node.getBoundingClientRect()
    }
  }
  const rect = field.getBoundingClientRect()
  // A tall textarea: the caret is somewhere inside; keep its first lines in view.
  return { top: rect.top, bottom: Math.min(rect.bottom, rect.top + 64) }
}

/** Scrolling areas around the field, outermost last. A code editor's own scroller doesn't count. */
function scrollersAround(field: HTMLElement): HTMLElement[] {
  const out: HTMLElement[] = []
  let el = (field.closest('.cm-editor') as HTMLElement | null ?? field).parentElement
  while (el && el !== document.body) {
    if (/(auto|scroll)/.test(getComputedStyle(el).overflowY)) out.push(el)
    el = el.parentElement
  }
  return out
}

function unpad() {
  for (const [el, padding] of padded) el.style.paddingBottom = padding
  padded.clear()
}

function setLifted(next: boolean) {
  lifted = next
  const root = document.documentElement
  if (next) root.style?.setProperty('--app-height', `${visibleHeight()}px`)
  else root.style?.removeProperty?.('--app-height')
}

/** Keep the caret above the keyboard by scrolling the area it sits in; lift the shell if that can't. */
function keepCaretVisible() {
  const field = document.activeElement as HTMLElement | null
  if (!liveKeyboard.value || !field) return
  if (lifted) { setLifted(true); return }
  const bottom = visibleBottom()
  for (const scroller of scrollersAround(field)) {
    const box = scroller.getBoundingClientRect()
    const covered = Math.max(0, Math.round(box.bottom - bottom))
    if (!padded.has(scroller)) padded.set(scroller, scroller.style.paddingBottom)
    const base = padded.get(scroller)!
    scroller.style.paddingBottom = base
    if (covered) {
      const own = parseFloat(getComputedStyle(scroller).paddingBottom) || 0
      scroller.style.paddingBottom = `${own + covered}px`
    }
    const caret = caretRect(field)
    if (!caret) return
    const limit = Math.min(box.bottom, bottom) - CARET_MARGIN
    const top = Math.max(box.top, window.visualViewport?.offsetTop || 0) + CARET_MARGIN
    if (caret.bottom > limit) scroller.scrollTop += caret.bottom - limit
    else if (caret.top < top) scroller.scrollTop -= top - caret.top
  }
  const caret = caretRect(field)
  if (caret && caret.top > bottom - CARET_MARGIN) setLifted(true)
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
  document.documentElement.toggleAttribute?.('data-keyboard', liveKeyboard.value)
  // The shell never scrolls itself; whatever needs to move is a scroller inside it.
  if (editing && (window.scrollY !== 0 || window.scrollX !== 0)) window.scrollTo?.(0, 0)
  if (liveKeyboard.value) keepCaretVisible()
  else { unpad(); if (lifted) setLifted(false) }
}

let caretFrame = 0
function onCaretMove() {
  if (!liveKeyboard.value || caretFrame) return
  caretFrame = requestAnimationFrame(() => { caretFrame = 0; keepCaretVisible() })
}

if (hasWindow) {
  window.visualViewport?.addEventListener('resize', refreshKeyboard)
  window.visualViewport?.addEventListener('scroll', refreshKeyboard)
  window.addEventListener?.('resize', refreshKeyboard)
  // Focus moves before the keyboard animates; blur may not resize at all when
  // focus jumps between two fields, so re-read after the move settles. A new
  // field starts over: it may sit in a scroller where the last one didn't.
  document.addEventListener?.('focusin', () => {
    unpad()
    if (lifted) setLifted(false)
    requestAnimationFrame(refreshKeyboard)
  })
  document.addEventListener?.('focusout', () => setTimeout(refreshKeyboard, 0))
  // Typing, a new line, a tap elsewhere in the text: the caret moved.
  document.addEventListener?.('selectionchange', onCaretMove)
  document.addEventListener?.('input', onCaretMove, true)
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
