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
 * window. A roomy layout never shrinks for it; see "Keyboard tracking" for how
 * a field stays in view.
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
const TAP_TARGETS = 'input, textarea, select, button, a, label, summary, [contenteditable], [tabindex]:not([tabindex="-1"]), [draggable="true"], '
  + ['button', 'link', 'checkbox', 'radio', 'switch', 'tab', 'option', 'slider', 'combobox', 'textbox', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'treeitem', 'gridcell']
    .map((role) => `[role="${role}"]`).join(', ')
// A finger moving on these is working them, not putting the keyboard away.
const DRAG_TARGETS = 'input[type="range"], canvas, [role="slider"], [draggable="true"], [data-sheet-no-drag]'
// Pulling down this far puts the keyboard away.
const DISMISS_PULL = 24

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
const liveSlid = ref(false)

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
 * Platforms report the keyboard in two ways: the window itself shrinks (both
 * phone shells: SwiftUI's keyboard avoidance, Android's adjustResize) or only
 * the visual viewport does (Safari). Neither may squeeze a roomy layout: with
 * 270px left, side-by-side panels collapse to nothing. So on a roomy screen the
 * shell keeps its full height, the keyboard covers the bottom, and:
 * - A field in a scrolling area scrolls just enough to keep the caret in view;
 *   the area gets room under its content for the covered part.
 * - If that area would be a sliver (header and banners above it), the whole
 *   shell slides up so the area starts at the top of the screen
 *   (`keyboardSlid`). Nothing changes size.
 * - Where scrolling can't bring the field into view (a composer pinned to the
 *   bottom) the shell does shrink to the visible height
 *   (`data-keyboard-lifted`), and the screen hides what won't fit.
 * Narrow phones follow the window: their tool drawer is built for that.
 */
let fullHeight = 0
let fullWidth = 0
let lifted = false
let shift = 0
let closing: ReturnType<typeof setTimeout> | null = null
const CARET_MARGIN = 16
// Less room than this for the scrolling area and the shell slides up.
const SLIVER = 260
const SLIDE_MARGIN = 8
// Scrolling areas given room for the keyboard: the element and its own bottom padding.
const padded = new Map<HTMLElement, string>()

function visibleHeight(): number {
  return Math.round(window.visualViewport?.height ?? window.innerHeight)
}
function visibleBottom(): number {
  const vv = window.visualViewport
  return vv ? (vv.offsetTop || 0) + vv.height : window.innerHeight
}

function setRootVar(name: string, px: number | null) {
  const style = document.documentElement.style
  if (px == null) style?.removeProperty?.(name)
  else style?.setProperty(name, `${px}px`)
}

/** How far the shell still has to travel up: rects read mid-slide are corrected to where they will land. */
function slideLeft(): number {
  const shell = document.querySelector?.('.compact-shell')
  if (!shell) return 0
  return shift + Math.round(shell.getBoundingClientRect().top)
}

function setShift(px: number) {
  shift = px
  liveSlid.value = px > 0
  setRootVar('--app-shift', px || null)
  document.documentElement.toggleAttribute?.('data-keyboard-slid', px > 0)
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

/** Scrolling areas around the field, innermost first. A code editor scrolls its own text, so it comes along but gets no padding. */
function scrollersAround(field: HTMLElement): HTMLElement[] {
  const out: HTMLElement[] = []
  let el = field.parentElement
  while (el && el !== document.body) {
    if (/(auto|scroll)/.test(getComputedStyle(el).overflowY)) out.push(el)
    el = el.parentElement
  }
  return out
}
const isEditorScroller = (el: HTMLElement) => !!el.classList?.contains('cm-scroller')

function unpad() {
  for (const [el, padding] of padded) el.style.paddingBottom = padding
  padded.clear()
}

function setLifted(next: boolean) {
  lifted = next
  // The shrunken shell already makes the room: padding as well would push the
  // field back out of view.
  if (next) { setShift(0); unpad() }
  document.documentElement.toggleAttribute?.('data-keyboard-lifted', next)
  setRootVar('--app-height', next ? visibleHeight() : isRoomy.value && liveKeyboard.value ? fullHeight : null)
}

/** Slide the shell up when the area the field scrolls in would only be a sliver. */
function placeShell(field: HTMLElement) {
  const area = scrollersAround(field).find((el) => !isEditorScroller(el))
  if (!area?.closest?.('.compact-shell')) { setShift(0); return }
  const visible = visibleHeight()
  // Where the area starts with the shell at rest.
  const top = Math.round(area.getBoundingClientRect().top - slideLeft() + shift)
  // Starting near or under the keyboard, it is a dock at the bottom: that lifts.
  if (visible - top >= SLIVER || top + 64 > visible) { setShift(0); return }
  setShift(Math.max(0, Math.min(top - SLIDE_MARGIN, fullHeight - visible)))
}

/** Keep the caret above the keyboard by scrolling what it sits in; lift the shell if that can't. */
function keepCaretVisible(reveal = false) {
  const field = document.activeElement as HTMLElement | null
  if (!liveKeyboard.value || !field) return
  if (lifted) { setLifted(true); return }
  const left = slideLeft()
  const bottom = visibleBottom()
  const viewTop = window.visualViewport?.offsetTop || 0
  // The field with its own toolbar, where it has one.
  const frame = field.closest?.('[data-keyboard-frame]') ?? null
  for (const scroller of scrollersAround(field)) {
    const rect = scroller.getBoundingClientRect()
    const box = { top: rect.top - left, bottom: rect.bottom - left }
    const inner = isEditorScroller(scroller)
    if (!inner) {
      const covered = Math.max(0, Math.round(box.bottom - bottom))
      if (!padded.has(scroller)) padded.set(scroller, scroller.style.paddingBottom)
      const at = scroller.scrollTop
      scroller.style.paddingBottom = padded.get(scroller)!
      if (covered) {
        const own = parseFloat(getComputedStyle(scroller).paddingBottom) || 0
        scroller.style.paddingBottom = `${own + covered}px`
      }
      if (scroller.scrollTop !== at) scroller.scrollTop = at
    }
    const margin = inner ? 0 : CARET_MARGIN
    const limit = Math.min(box.bottom, bottom) - margin
    const top = Math.max(box.top, viewTop) + margin
    // The keyboard just opened: show the whole frame if it fits.
    if (reveal && !inner && frame) {
      const f = frame.getBoundingClientRect()
      const over = f.bottom - left - (limit + CARET_MARGIN - SLIDE_MARGIN)
      const room = f.top - left - (top - CARET_MARGIN + SLIDE_MARGIN)
      if (over > 0) scroller.scrollTop += Math.min(over, Math.max(0, room))
      else if (room < 0) scroller.scrollTop += room
    }
    const caret = caretRect(field)
    if (!caret) return
    if (caret.bottom - left > limit) scroller.scrollTop += caret.bottom - left - limit
    else if (caret.top - left < top) scroller.scrollTop -= top - (caret.top - left)
  }
  // Nothing around it scrolls: any of it under the keyboard stays there, so a
  // tall draft counts by its bottom edge, not by a first line that still shows.
  const pinned = !scrollersAround(field).some((el) => !isEditorScroller(el))
  const caret = caretRect(field)
  const hidden = pinned
    ? field.getBoundingClientRect().bottom - left > bottom
    : !!caret && caret.top - left > bottom - CARET_MARGIN
  if (hidden) setLifted(true)
}

function refreshKeyboard() {
  const h = visibleHeight()
  const w = window.innerWidth
  const editing = editingText()
  if (w !== fullWidth || h > fullHeight) {
    fullWidth = w
    fullHeight = h
    if (closing) { clearTimeout(closing); closing = null }
  } else if (!editing && h !== fullHeight && !closing) {
    // Without a focused field the window is whatever it is now, once a closing
    // keyboard has had time to give its space back.
    if (h >= fullHeight - KEYBOARD_MIN || !liveKeyboard.value) fullHeight = h
    else closing = setTimeout(() => { closing = null; if (!editingText()) fullHeight = visibleHeight(); refreshKeyboard() }, 600)
  }
  const covered = h < fullHeight - KEYBOARD_MIN
  if (closing && (!covered || editing)) { clearTimeout(closing); closing = null }
  liveKeyboard.value = covered && (editing || !!closing)
  document.documentElement.toggleAttribute?.('data-keyboard', liveKeyboard.value)
  // The page never scrolls itself; whatever needs to move is inside it.
  if (window.scrollY !== 0 || window.scrollX !== 0) window.scrollTo?.(0, 0)
  if (!liveKeyboard.value) {
    unpad()
    setShift(0)
    if (lifted) setLifted(false)
    setRootVar('--app-height', null)
    setRootVar('--keyboard-top', null)
    return
  }
  setRootVar('--keyboard-top', h)
  // Closing: hold still until the space is back, so nothing squeezes on the way.
  if (!editing) return
  if (isRoomy.value && !lifted) {
    setRootVar('--app-height', fullHeight)
    placeShell(document.activeElement as HTMLElement)
  }
  keepCaretVisible(true)
  // Screens rearrange for the keyboard (strips step aside, a draft gets
  // shorter), which can move the field once more.
  onCaretMove()
}

/** Put the software keyboard away. Does nothing when it isn't up, so a hardware keyboard keeps its focus. */
export function dismissKeyboard() {
  if (liveKeyboard.value) (document.activeElement as HTMLElement | null)?.blur?.()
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
  window.addEventListener?.('scroll', () => { if (liveKeyboard.value) window.scrollTo?.(0, 0) })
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
    dismissKeyboard()
  }, true)
  // Pulling down anywhere outside the text also closes it, as native lists and
  // chats do, so a screen full of buttons can't trap anyone in the keyboard.
  let pull: { id: number, x: number, y: number } | null = null
  document.addEventListener?.('touchstart', (event) => {
    const touch = event.touches[0]
    const target = event.target
    pull = liveKeyboard.value && event.touches.length === 1 && target instanceof Element
      && !document.activeElement?.contains(target) && !target.closest(DRAG_TARGETS)
      ? { id: touch.identifier, x: touch.clientX, y: touch.clientY }
      : null
  }, { passive: true, capture: true })
  document.addEventListener?.('touchmove', (event) => {
    if (!pull) return
    const touch = Array.from(event.changedTouches).find((t) => t.identifier === pull!.id)
    if (!touch) return
    const dy = touch.clientY - pull.y
    const dx = Math.abs(touch.clientX - pull.x)
    if (dy < DISMISS_PULL && dx < DISMISS_PULL) return
    if (dy >= DISMISS_PULL && dy > dx) dismissKeyboard()
    pull = null
  }, { passive: true, capture: true })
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
/** The keyboard is up and the shell slid up under it: the header is off screen. */
const keyboardSlid = computed(() => liveSlid.value)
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
    keyboardSlid,
    dismissKeyboard,
    isCoarsePointer,
    hasOverride,
    allowsAutofocus,
    setViewportOverride,
    clearViewportOverride,
  }
}
