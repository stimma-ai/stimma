// One editor's state: the last good timeline, the person's hand edits, the
// selection and the playhead. Every hand edit updates the draft at once,
// asks the server for the timeline it makes (the newest request wins), and
// saves the draft a moment later. Each gesture is one step of undo; the
// playhead, the selection and the steps live in the video's session, so they
// outlast this editor.
import { computed, inject, provide, reactive, shallowRef, watch, type InjectionKey } from 'vue'
import type { AudioItem, CardItem, Edits, GraphicItem, Override, OverrideKey, Take, TextItem, Timeline, TimelineItem, VisualItem } from './types'
import { END_FADE, SHAPE, chooseTake, emptyEdits, getPath, rebaseEdits, hasEdits, mergeEdits, pathKey, sameEdits, setOrder, setOverride, setParam, tidyEdits, undoOverride, type EditPath } from './edits'
import { allItems, frameFloor, hasCaptions, holdsTime, isBed, isCaptions, isLayer, isOnPicture, isSpoken, itemEnd, moveManyTo, nextCut, orderEdit, planSoundTrim, planTextTrim, planTrim, rowsOf, shotAt, stepFrames as stepFramesFrom, thingOf, transitionOf, valueInEffect, wholeTemplate, type Side } from './timeline'
import { closeStep, emptyHistory, heldAfter, record, redoStep, rebaseHistory, undoStep, type Held } from './history'
import { moveSession, sessionFor, sessionKey } from './session'
import { effective, effectivePart, type Effective } from './effective'
import * as api from './api'
import * as adding from './adding'
import type { Player } from './player'
import { FrameFeed } from './frameFeed'
import { textLead } from './timeline'
import { addToast } from '../composables/useToasts'
import { applyLists, keySig, parseRef, refName, remapPicks, removedKeys, type Animated, type KeyChange, type KeyRef } from './dopeSheet'
import type { Key } from './motion'
import { listenIn } from './said'

const DRAFT_SAVE_DELAY = 500
/** While words are typed the picture waits for a pause this long; the draft does not. */
const TYPING_DELAY = 300
/** How long a copy may be asked for, with everything waiting for it, before it is given up. */
const COPY_DEADLINE = 10_000

export interface EditorOptions {
  mediaId: () => number
  assetId: () => number | null
  chatId: () => number | string | null
}

export function createProductionEditor(opts: EditorOptions) {
  const session = sessionFor(sessionKey(opts.assetId(), opts.mediaId()))
  const state = reactive({
    timeline: null as Timeline | null,
    /** The program could not make a timeline; the last good one stays up. */
    error: null as { error: string; line?: number | null } | null,
    /** The server could not be reached. */
    failure: null as string | null,
    draft: emptyEdits() as Edits,
    loading: true,
    updating: false,
    saving: false,
    selected: session.selected,
    /** Several parts picked together, the selected one among them; empty when there is only that one. */
    picked: [] as string[],
    /** Keyframes picked on the dope sheet, by name (item|property|place in its list). */
    keys: [] as string[],
    /** The key last pressed there alone. */
    pressed: null as KeyRef | null,
    focus: session.focus,
    t: session.t,
    /** Something that will be picked when it is there is on its way: until then nothing is changed on what was. */
    making: false,
    /** The text just added, whose words are waiting to be typed. */
    typing: null as string | null,
    playing: false,
    loop: false,
    /** The parts that play again and again; empty for none. */
    loopParts: [] as string[],
    muted: false,
    volume: 1,
  })
  const player = shallowRef<Player | null>(null)
  /** The frames of drawn words and graphics, as the server finishes them. */
  const frames = new FrameFeed(() => state.t, () => { void refresh() })
  frames.setTimeline(state.timeline)
  /** The take under the pointer, and where its small picture is. */
  const peek = shallowRef<{ take: Take; at: DOMRect } | null>(null)
  function peekAt(take: Take | null, e?: PointerEvent) {
    peek.value = take && e?.pointerType === 'mouse' ? { take, at: (e.currentTarget as HTMLElement).getBoundingClientRect() } : null
  }

  const items = computed(() => allItems(state.timeline))
  /** The words and graphics as they are right now, the changes on their way included: what is read, copied and changed. */
  const live = computed(() => items.value.filter((i): i is TextItem | GraphicItem => i.kind === 'text' || i.kind === 'graphic').map(it => effective(it, key => handNow(state.draft, it.id, key))) as Array<Effective & Animated>)
  const liveItem = (id: string | null) => {
    const it = live.value.find(i => i.id === id) || items.value.find(i => i.id === id) || null
    return !it || it.kind === 'text' || it.kind === 'graphic' ? it : effectivePart(it, key => handNow(state.draft, it.id, key), state.timeline!)
  }
  const selectedItem = computed<TimelineItem | null>(() => liveItem(state.selected))
  /** Everything a change in the panel applies to: the selected part, or all that were picked with it. */
  const selectedItems = computed<TimelineItem[]>(() => {
    const it = selectedItem.value
    if (!it) return []
    return state.picked.length ? items.value.filter(i => state.picked.includes(i.id)).map(i => liveItem(i.id)!) : [it]
  })
  const dirty = computed(() => hasEdits(state.draft))
  const canUndo = computed(() => session.history.undo.length > 0)
  const canRedo = computed(() => session.history.redo.length > 0)

  watch(() => state.t, t => { session.t = t })
  watch(() => [state.selected, state.focus] as const, ([selected, focus]) => { session.selected = selected; session.focus = focus })

  // ---- the playhead and the selection --------------------------------------------------
  // Stopped, the selected item is always one the playhead is in, so the panel
  // is about the picture on screen. Moving the playhead out of it selects the
  // shot it lands in; a timeline that moves the item takes the playhead along.
  // While playing the selection holds still: a control must not change shots
  // under the pointer.

  const onScreen = (it: TimelineItem | null) => !!it && holdsTime(it, state.t, state.timeline?.duration || 0)
  /** Several picked by hand stay picked wherever the playhead goes; a whole template is one thing like any other. */
  const pickedByHand = () => state.picked.length > 0 && !wholeTemplate(state.timeline, selectedItems.value)
  const selectionOnScreen = () => selectedItems.value.some(onScreen)
  /** Where the playhead was sent without the selection. */
  let visited: number | null = null
  function followPlayhead() {
    if (state.t === visited) return
    visited = null
    if (state.playing || !state.timeline || pickedByHand() || selectionOnScreen()) return
    const shot = shotAt(state.timeline, state.t)
    if (shot) select(shot.id)
  }
  watch(() => [state.t, state.playing] as const, followPlayhead)

  // ---- the timeline --------------------------------------------------------------------

  let inFlight = false
  let again = false
  /** The changes the timeline in view was made with. */
  let shown = emptyEdits()
  let disposed = false
  /** Set while typing holds the next refresh back. */
  let typingTimer: ReturnType<typeof setTimeout> | null = null
  function refreshSoon() {
    if (typingTimer) clearTimeout(typingTimer)
    state.updating = true
    typingTimer = setTimeout(() => { void refresh() }, TYPING_DELAY)
  }
  async function refresh(): Promise<void> {
    if (typingTimer) { clearTimeout(typingTimer); typingTimer = null }
    if (inFlight) { again = true; return }
    inFlight = true
    state.updating = true
    try {
      do {
        again = false
        const sent = state.draft
        try {
          const res = await api.fetchTimeline(mediaNow(), sent)
          if (disposed) return
          settle('picture', null)
          // Something was changed since: a picture of part of the changes is never shown.
          if (again || typingTimer) continue
          if (res.ok) {
            state.error = null
            shown = sent
            accept(res.timeline)
          } else {
            letCome()
            state.error = { error: res.error || 'Something went wrong', line: res.line ?? null }
          }
        } catch (error: any) {
          if (disposed) return
          if (again || typingTimer) continue
          settle('picture', error?.response?.data?.detail || "Couldn't update the video", error)
        }
      } while (again)
    } finally {
      inFlight = false
      state.updating = typingTimer != null
    }
  }

  function accept(doc: Timeline) {
    state.timeline = doc
    frames.setTimeline(doc)
    if (state.picked.length) {
      const left = state.picked.filter(id => allItems(doc).some(i => i.id === id))
      state.picked = left.length > 1 ? left : []
      if (left.length && !left.includes(state.selected!)) state.selected = left[0]
    }
    if (state.selected && !allItems(doc).some(i => i.id === state.selected)) {
      state.selected = null
      state.focus = null
    }
    if (state.t > doc.duration) state.t = doc.duration
    const p = player.value
    if (p) {
      p.setTimeline(doc)
      if (!p.playing) p.seek(state.t)
    }
    const arrived = arriving && allItems(doc).find(i => i.id === arriving!.id)
    if (arriving && arrived) {
      const { focus, then } = arriving
      arriving = null
      state.making = !!asking
      select(arrived.id)
      if (focus) state.typing = arrived.id
      then?.(arrived)
    } else if (arriving) letCome() // It has every change so far: what is not in it is not coming.
    const from = replay
    replay = null
    if (from && state.playing) {
      reveal = null
      playFrom(from)
    } else if (reveal) {
      const id = reveal
      reveal = null
      revealItem(id)
    } else if (!state.playing && state.t !== visited && !pickedByHand() && state.selected && !selectionOnScreen()) revealItem(state.selected)
    followPlayhead()
  }

  /** While playing, go on from an item's start: a take just picked is seen from its beginning. */
  let replay: string | null = null
  function playFrom(id: string) {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (it) seek(it.start)
  }

  /**
   * Pick a take for an item. Playing, it is seen from its start, the current
   * one too; stopped, the playhead stays put.
   */
  function pickTake(id: string, takeId: string) {
    const it = allItems(state.timeline).find(i => i.id === id)
    const slot = it && 'slot' in it ? it.slot : null
    if (!slot) return
    if (state.timeline?.slots?.[slot]?.chosen === takeId) {
      if (state.playing) playFrom(id)
      return
    }
    edit(e => chooseTake(e, slot, takeId), { reveal: id, replay: id })
  }

  /** Bring the playhead into an item, unless it is already there. */
  let reveal: string | null = null
  function revealItem(id: string) {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (!it) return
    if (onScreen(it)) return
    player.value?.pause()
    const fps = state.timeline?.fps || 24
    // Past its end (it got shorter), its last frame; else where it is fully there.
    if (state.t >= itemEnd(it) && state.t - itemEnd(it) < 1) return seek(frameFloor(itemEnd(it) - 0.5 / fps, fps))
    const lead = it.kind === 'text' || it.kind === 'graphic' ? textLead(it) : transitionOf(it).duration
    seek(frameFloor(Math.min(it.start + lead + 0.5 / fps, itemEnd(it) - 0.5 / fps), fps))
  }

  // ---- the draft -----------------------------------------------------------------------

  // The version this editor is over: the one it was opened on, then each it saves. Only a save changes it, whatever comes into view.
  let version = { media: opts.mediaId(), asset: null as number | null }
  const mediaNow = () => version.media
  /** Whether a version coming into view after `before` is where this editor is, or one it saved on the way there. */
  const savedHere = new Set<number>()
  const goesOn = (mediaId: number, before: number | undefined) => mediaId === version.media || (savedHere.has(mediaId) && mediaId > (before ?? 0))
  const assetNow = () => version.asset ?? opts.assetId()
  let draftTimer: ReturnType<typeof setTimeout> | null = null

  /** Another version of this video is being saved: this one is watched, and changed when that is done. */
  const locked = computed(() => session.saving && !state.saving)
  const editing = computed(() => session.editing && !locked.value)
  watch(locked, on => { if (!on && !disposed) void load() })

  async function load() {
    state.loading = true
    if (locked.value) {
      // The steps back, and the draft, are of what is being saved.
      session.history = emptyHistory()
      await refresh()
      state.loading = false
      return
    }
    // What the editor before this one had is stored first; only what did not get there is taken from here.
    await session.storing
    if (disposed || locked.value) return
    if (session.draft && session.unsent) state.draft = mergeEdits(session.draft, state.draft)
    if (!session.unsent || session.unread) await readDraft()
    if (disposed) return
    // Somebody else, the agent mostly, made a version since: the steps before it have nothing left to take back.
    if (session.draftMedia != null && mediaNow() > session.draftMedia && !hasEdits(state.draft)) session.history = emptyHistory()
    session.draft = state.draft
    session.draftMedia = mediaNow()
    if (session.unsent) scheduleDraftSave()
    await refresh()
    state.loading = false
  }

  /** Read the stored draft under what was changed meanwhile; false when it could not be. */
  let reading: Promise<boolean> | null = null
  function readDraft(): Promise<boolean> {
    const assetId = assetNow()
    if (assetId == null) return Promise.resolve(true)
    session.unread = true
    return reading ||= api.fetchDraft(assetId, mediaNow()).then(stored => {
      if (disposed) return false
      session.unread = false
      session.written = stored.token ? { token: stored.token, left: stored.edits } : null
      session.draft = state.draft = mergeEdits(stored.edits, state.draft)
      settle('draft', null)
      return true
    }, error => {
      settle('draft', "Couldn't load your earlier changes", error)
      return false
    }).finally(() => { reading = null })
  }

  function storeDraft() {
    if (draftTimer) { clearTimeout(draftTimer); draftTimer = null }
    if (session.unread) {
      // One nobody has seen is not written over: it is read first, and what was changed goes on top.
      const changed = hasEdits(state.draft)
      void readDraft().then(ok => { if (ok) { void refresh(); if (changed) storeDraft() } })
      return
    }
    store(toStore())
  }

  /** The draft as it is stored. It says of all that is being saved, or will be for a download, what it is now, taken back or not: so it is right over this version and over the ones saved. */
  const toStore = () => [submittedNow, ...[...held].map(h => h.now.edits)].reduce<Edits>((out, going) =>
    (going ? mergeEdits(rebaseEdits(state.draft, going, session.history.base), out) : out), state.draft)

  /** Write the draft, after any writing of it still on its way. */
  let sending: Edits | null = null
  function store(draft: Edits) {
    const assetId = assetNow()
    if (assetId == null) return
    sending = draft
    const before = session.storing
    const { changes } = session
    session.storing = (async () => {
      await before
      try {
        if (hasEdits(draft)) {
          const token = await api.saveDraft(assetId, draft)
          session.written = token ? { token, left: draft } : null
        } else if (session.written) { await api.deleteDraft(assetId, session.written.token); session.written = null }
        if (session.changes === changes) session.unsent = false
        settle('draft', null)
        return true
      } catch (error) {
        settle('draft', "Couldn't keep your changes", error)
        return false
      } finally { if (sending === draft) sending = null }
    })()
  }

  // ---- when the server cannot be reached ---------------------------------------------------
  // What did not get through is tried again by itself: when the connection is back, and now and then until it is.

  const failed = { picture: null as string | null, draft: null as string | null }
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retries = 0
  function settle(what: 'picture' | 'draft', message: string | null, error?: any) {
    if (disposed) return
    failed[what] = message
    // It may be a while: what was picked is to be had again.
    if (message && what === 'picture') letCome()
    state.failure = failed.draft || failed.picture
    if (!state.failure) retries = 0
    // An answer that says no says it again.
    if (message && !(error?.response?.status < 500) && !retryTimer) retryTimer = setTimeout(retry, Math.min(30_000, 2000 * 2 ** retries++))
  }
  function retry() {
    if (retryTimer) { clearTimeout(retryTimer); retryTimer = null }
    if (failed.picture) void refresh()
    if (failed.draft) storeDraft()
  }
  const online = () => { retries = 0; retry() }
  window.addEventListener('online', online)

  function scheduleDraftSave() {
    if (draftTimer) clearTimeout(draftTimer)
    draftTimer = setTimeout(storeDraft, DRAFT_SAVE_DELAY)
  }

  /** The value in effect for one stored path, as the timeline shows it (null: the program's). */
  const valueOf = (p: EditPath): unknown => valueInEffect(state.timeline, p)

  /** One item's value by hand right now, in draft `e`: the timeline may not have the last changes yet. */
  function handNow<K extends OverrideKey>(e: Edits, id: string, key: K): Override[K] | null {
    const drafted = e.overrides[id]?.[key]
    if (drafted !== undefined) return drafted
    return beforeDraft(['o', id, key]) as Override[K] | null
  }
  /** What is in effect for a path the draft does not hold. Taken out of it again, that is what it was before: the timeline still shows the change. */
  function beforeDraft(path: EditPath): unknown {
    const base = session.history.base
    if (state.updating && pathKey(path) in base) return base[pathKey(path)]
    // A change stored before this editor was opened: nobody knows what was there before it, and it is the program's as a rule.
    return state.updating && getPath(shown, path) !== undefined ? null : valueOf(path)
  }
  /** One of the whole video's own settings right now; null for the program's. */
  function paramNow(name: string): unknown {
    // The video has every change: what it made of this one is what it is.
    if (!state.updating && !state.error && !state.failure) return valueOf(['p', name])
    const drafted = state.draft.params[name]
    return drafted !== undefined ? drafted : beforeDraft(['p', name])
  }

  /**
   * Apply one hand edit: instant locally, then the timeline, then the stored
   * draft. Changes with the same `group` in quick succession are one undo
   * step; `reveal` brings the playhead into that item once the timeline is back, and
   * `replay` plays on from its start if the video is playing then. `typing` lets
   * the timeline wait for a pause; the draft has the change at once all the same.
   */
  function edit(change: (e: Edits) => Edits, opts: { group?: string; reveal?: string | null; replay?: string | null; typing?: boolean } = {}) {
    if (disposed || locked.value) return
    // While a copy is asked for nothing is changed: what is, is changed right after.
    if (asking) return void coming.then(() => edit(change, opts))
    const before = state.draft
    const wanted = adding.captionedPieces(state.timeline, before, adding.rehomed(state.timeline, before, change(before)))
    if (sameEdits(before, wanted)) return
    // Put back to how it was, it is no change: nothing is left to save.
    const { base } = record(session.history, before, wanted, { valueOf: beforeDraft })
    const next = tidyEdits(wanted, base)
    if (sameEdits(before, next)) return
    session.history = { ...record(session.history, before, next, { group: opts.group }), base }
    commit(next, opts.typing)
    if (opts.reveal) reveal = opts.reveal
    if (opts.replay) replay = opts.replay
  }

  function commit(next: Edits, typing = false) {
    state.draft = next
    session.draft = next
    session.unsent = true
    session.changes++
    // Between a save and the new version coming into view, changes are to the new one.
    session.draftMedia = mediaNow()
    if (typing) refreshSoon()
    else void refresh()
    scheduleDraftSave()
  }

  function undo() {
    if (asking) return
    const r = undoStep(session.history, state.draft)
    if (!r) return
    session.history = r.history
    commit(r.draft)
  }

  function redo() {
    if (asking) return
    const r = redoStep(session.history, state.draft)
    if (!r) return
    session.history = r.history
    commit(r.draft)
  }

  function reset() {
    if (!hasEdits(state.draft)) return
    edit(() => emptyEdits())
  }

  // ---- the dope sheet's keyframes -------------------------------------------------------

  /** What the dope sheet shows: every selected part that can have keyframes. */
  const sheetItems = computed(() => {
    const ids = new Set(selectedItems.value.map(i => i.id))
    return live.value.filter(i => ids.has(i.id))
  })
  /** What stops the drag under way, of keyframes or on the picture, and puts it back. */
  const keyDrag = { cancel: null as (() => void) | null }

  /** What each picked key held when it was picked, to find it again when its list changes. */
  let pickSigs = new Map<string, string>()
  /** Pick keyframes on the dope sheet; `key` is what one will hold once a change being made lands. */
  function pickKeys(list: ReadonlyArray<{ ref: KeyRef; key?: Key }>) {
    const next = new Map<string, string>()
    for (const p of list) {
      const key = p.key ?? (sheetItems.value.find(i => i.id === p.ref.id)?.motion?.keys?.[p.ref.prop]?.[p.ref.i] as Key | undefined)
      if (key) next.set(refName(p.ref), keySig(key))
    }
    pickSigs = next
    state.keys = [...next.keys()]
  }
  /** The keyframes picked on the dope sheet that are still there, on items it shows. */
  const pickedKeys = computed<KeyRef[]>(() => state.keys.map(parseRef).filter(r => {
    const k = sheetItems.value.find(i => i.id === r.id)?.motion?.keys?.[r.prop]?.[r.i]
    return !!k && keySig(k) === pickSigs.get(refName(r))
  }))
  // A list reordered or changed elsewhere (the Motion panel, undo) keeps the picks on their keys; picks on items no longer shown go.
  watch(sheetItems, (all, before) => {
    if (!state.keys.length) return
    const now = remapPicks(all, before, state.keys.map(n => ({ ref: parseRef(n), sig: pickSigs.get(n) || '' })))
    if (now.length === state.keys.length && now.every((p, i) => refName(p.ref) === state.keys[i])) return
    pickSigs = new Map(now.map(p => [refName(p.ref), p.sig]))
    state.keys = [...pickSigs.keys()]
  })

  /** A change to keyframe lists, written by hand as one step, and the keys picked after it. */
  function editKeys(change: KeyChange, opts: { group?: string; reveal?: string | null } = {}) {
    // The keys of a way in or out just picked are not here yet: a change now would write the old ones back over it.
    if (live.value.some(i => i.pending?.some(p => change.lists[i.id]?.[p]))) return
    if (Object.keys(change.lists).length) edit(e => applyLists(e, id => handNow(e, id, 'motion'), change.lists), opts)
    pickKeys(change.picks)
  }

  /** Take out the keyframes picked on the dope sheet; false when none are. */
  function removeKeys(): boolean {
    const refs = session.keyframes ? pickedKeys.value : []
    if (!refs.length) return false
    editKeys(removedKeys(live.value, refs))
    return true
  }

  /** Take what is selected out of the video. One part of a template takes the whole template with it. */
  function removeSelected() {
    const ids = selectedItems.value.map(i => i.id)
    const group = ids.length === 1 ? selectedItems.value[0].template?.id : null
    if (group) { removeTemplate(group); return }
    if (ids.length < 2) { if (ids[0]) remove(ids[0]); return }
    edit(e => ids.reduce((next, id) => setOverride(next, id, 'hidden', true), e))
    select(rowsOf(state.timeline).main.find(m => !ids.includes(m.id))?.id ?? null)
  }

  /** Take an item out of the video, by hand. */
  function remove(id: string) {
    const doc = state.timeline
    const main = rowsOf(doc).main
    const i = main.findIndex(m => m.id === id)
    if (i < 0) {
      if (!allItems(doc).some(it => it.id === id)) return
      edit(e => setOverride(e, id, 'hidden', true))
      select(shotAt(doc, state.t)?.id ?? null)
      return
    }
    const neighbor = main[i + 1] || main[i - 1] || null
    edit(e => setOverride(e, id, 'hidden', true))
    select(neighbor ? neighbor.id : null)
  }

  /** Take a whole template out of the video: every part, in one step. */
  function removeTemplate(templateId: string) {
    edit(adding.removeTemplate(state.timeline, templateId))
    select(shotAt(state.timeline, state.t)?.id ?? null)
  }

  /** Put every part of a removed template back, in one step. */
  function restoreTemplate(templateId: string) {
    const first = adding.templateParts(state.timeline, templateId)[0]
    edit(adding.restoreTemplate(state.timeline, templateId), { reveal: first })
    if (first) select(first)
  }

  /** Put a removed item back. */
  function restore(id: string) {
    edit(e => undoOverride(e, id, ['hidden']), { reveal: id })
    select(id)
  }

  /** Move a main-track item to `index` in the order (an index among the others). */
  function moveItem(id: string, index: number, group: readonly string[] = [id]) {
    const doc = state.timeline
    if (!doc) return
    const ids = rowsOf(doc).main.map(m => m.id)
    if (!ids.includes(id)) return
    const next = moveManyTo(ids, group, index)
    if (next.every((x, i) => x === ids[i])) return
    const order = orderEdit(doc, next, state.draft.order !== undefined)
    edit(e => setOrder(e, order), { reveal: id })
  }

  // ---- adding ----------------------------------------------------------------------------

  /** Apply a change that makes a new item, and select it once the timeline has it. */
  function editAndSelect(change: adding.Change, id: string, focus: 'words' | null = null, then?: (it: TimelineItem) => void) {
    arriving = { id, focus, then }
    state.making = true
    edit(change, { reveal: id, group: `add:${id}` })
  }
  let arriving: { id: string; focus: 'words' | null; then?: (it: TimelineItem) => void } | null = null

  const shotAtPlayhead = () => {
    const it = selectedItem.value
    const main = rowsOf(state.timeline).main
    return main.find(m => m.id === it?.id && holdsTime(m, state.t, state.timeline?.duration || 0))
      || (shotAt(state.timeline, state.t) as VisualItem | CardItem | null)
  }
  /** Where the shot under the playhead would be cut; null when the playhead is too near an end of it. */
  const splitAt = computed(() => {
    // What is selected is what is cut: a sound, or else the shot. Words are not.
    const it = selectedItem.value
    if (it?.kind === 'audio') return adding.splitSoundTime(state.timeline, it, state.t)
    if (it?.kind === 'text') return null
    return adding.splitTime(state.timeline, shotAtPlayhead(), state.t)
  })

  /** Cut the shot under the playhead in two there. */
  function split() {
    const doc = state.timeline
    const sound = selectedItem.value
    if (doc && sound?.kind === 'audio') {
      if (splitAt.value == null) return
      player.value?.pause()
      const made = adding.splitSound(sound, splitAt.value)
      arriving = { id: made.id, focus: null }
      edit(made.change)
      return
    }
    const it = shotAtPlayhead() as VisualItem | CardItem | null
    if (!doc || !it || splitAt.value == null) return
    player.value?.pause()
    const at = splitAt.value
    const { id, change } = adding.split(doc, it, at)
    arriving = { id, focus: null }
    edit(e => adding.soundsBehind(doc, it, id, at)(change(e)))
    state.t = at
  }

  /** Take a clip apart where it cuts from one shot to another. */
  function splitAtCuts(id: string, cuts: readonly number[]) {
    const doc = state.timeline
    const it = rowsOf(doc).main.find(m => m.id === id)
    if (doc && it?.kind === 'clip') edit(adding.splitAtCuts(doc, it, cuts))
  }

  /** The video as it is with every change so far: asked for when the last ones are not back yet, for only the program knows all they do. */
  async function timelineNow(): Promise<Timeline | null> {
    if (!state.updating && !state.error && !failed.picture) return state.timeline
    const res = await api.fetchTimeline(mediaNow(), state.draft, AbortSignal.timeout(COPY_DEADLINE)).catch(() => null)
    if (res?.ok) return res.timeline
    addToast("Couldn't copy it. Try again in a moment.", 'error')
    return null
  }

  /** The copies asked for that are not in the draft yet: whoever saves waits for them. */
  let coming: Promise<unknown> = Promise.resolve()
  const allHere = () => coming
  /** One is being asked for, to be picked when it is there unless something else is meanwhile. */
  let asking: { pick: boolean } | null = null
  function bring(make: () => Promise<{ id?: string; change: adding.Change } | null>) {
    if (asking) return
    const mine = asking = { pick: true }
    state.making = true
    coming = Promise.all([coming, make().catch(() => null).then(made => {
      asking = null
      state.making = false
      if (disposed || !made?.id) return
      if (mine.pick) editAndSelect(made.change, made.id)
      else edit(made.change)
    })])
  }

  const duplicate = (id: string) => bring(async () => {
    const doc = await timelineNow()
    const it = allItems(doc).find(m => m.id === id)
    if (!doc || !it) return null
    return it.kind === 'text' || it.kind === 'graphic' ? adding.duplicateOver(doc, it)
      : it.kind === 'audio' ? adding.duplicateSound(doc, it)
      : rowsOf(doc).main.some(m => m.id === id) ? adding.duplicate(doc, it as VisualItem | CardItem) : null
  })

  /** Copy what is selected; false when there is nothing to copy. */
  function copy(): boolean {
    const ids = selectedItems.value.filter(i => i.track !== 'V2').map(i => i.id)
    if (!ids.length) return false
    const of = (doc: Timeline | null) => {
      const main = rowsOf(doc).main
      return allItems(doc).filter(i => ids.includes(i.id)).sort((a, b) => (main.findIndex(m => m.id === a.id) - main.findIndex(m => m.id === b.id)) || a.start - b.start)
    }
    // Nothing is there to paste until it is known as it is now.
    session.copied = []
    const copying = session.copying = timelineNow().then(of)
    void copying.then(list => { if (session.copying === copying) Object.assign(session, { copied: list, copying: null }) })
    return true
  }

  /** Put what was copied in at the playhead. */
  function paste(): boolean {
    if (!state.timeline || !(session.copied.length || session.copying)) return false
    const at = state.t
    bring(async () => {
      const copied = await session.copying ?? session.copied
      const doc = state.timeline
      if (!doc) return null
      const { ids, change } = adding.paste(doc, copied, shotAtPlayhead()?.id ?? null, frameFloor(at, doc.fps))
      return { id: ids[0], change }
    })
    return true
  }

  /** The shot's own sound as a sound by itself, selected. */
  function separateSound(id: string) {
    const it = allItems(state.timeline).find(i => i.id === id)
    const made = it?.kind === 'clip' && state.timeline ? adding.separateSound(state.timeline, it) : null
    if (made) editAndSelect(made.change, made.id)
  }

  const said = listenIn({ timeline: () => state.timeline, editing: () => editing.value, refresh: () => { void refresh() } })
  /** Everything said in the video that is not captioned yet. */
  const uncaptioned = computed(() => said.speakers.value.filter(v => !hasCaptions(state.timeline, v)))
  /** Show what is said in these as it is said; all of the new captions are selected. */
  function addCaptions(voices: readonly TimelineItem[]) {
    if (!state.timeline || !voices.length || state.making) return
    const { ids, change } = adding.captionLines(state.timeline, voices)
    // One whose words are known is sure to be there; where it turns out nobody speaks, none are.
    const first = Math.max(0, voices.findIndex(v => said.speech.value[(v as AudioItem).media_id]?.state === 'words'))
    editAndSelect(change, ids[first], null, () => {
      const here = ids.filter(id => items.value.some(i => i.id === id))
      if (here.length > 1) state.picked = here
    })
  }

  /** Which ends of the selected part could come to the playhead: it has to stand well inside. */
  const trimmable = computed(() => {
    const it = selectedItem.value
    if (!it || !state.timeline) return false
    const least = Math.min(adding.LEAST, it.duration / 2)
    return state.t - it.start >= least - 1e-6 && itemEnd(it) - state.t >= least - 1e-6
  })

  /** Bring one end of the selected part to the playhead. */
  function trimToPlayhead(side: Side) {
    const it = selectedItem.value
    const doc = state.timeline
    if (!it || !doc || !trimmable.value) return
    player.value?.pause()
    const at = frameFloor(state.t, doc.fps)
    const dt = side === 'start' ? at - it.start : at - itemEnd(it)
    const onMain = rowsOf(doc).main.some(m => m.id === it.id)
    const edits = onMain ? planTrim(it, side, dt, doc.fps).edits
      : it.kind === 'text' || it.kind === 'graphic' || isLayer(it) ? planTextTrim(it, side, dt, doc.fps, doc.duration).edits
      : planSoundTrim(it as AudioItem, side, dt, doc.fps).edits
    const ov = (it.ov || {}) as Record<string, unknown>
    edit(e => Object.entries(edits).reduce((next, [key, value]) =>
      (key === 'freeze' && !value && ov.freeze == null && !(it as VisualItem).freeze ? next : setOverride(next, it.id, key as OverrideKey, value as any)), e))
    // Where the picture under the playhead now is.
    if (onMain) seek(side === 'start' ? it.start : Math.max(it.start, at - 1 / doc.fps))
  }

  /** Even out the shots' own sound; says how many it changed. */
  async function evenSound(): Promise<number> {
    const levels = await api.fetchLoudness([...new Set(adding.heardShots(state.timeline).map(m => m.media_id))])
    if (!state.timeline) return 0
    const { count, change } = adding.evenSound(state.timeline, levels)
    if (count) edit(change)
    return count
  }

  /** Take the pauses out of a talking shot or a voice; false when it has none. */
  async function tighten(id: string): Promise<boolean> {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (it?.kind === 'audio') {
      const made = await api.tightenVoice(it.media_id, it.src_in, it.src_out)
      if (!made || !state.timeline) return false
      edit(adding.replaceSound(state.timeline, it, made.id, made.length), { reveal: id })
      return true
    }
    if (it?.kind !== 'clip') return false
    const peaks = await api.fetchPeaks(it.media_id)
    const doc = state.timeline
    if (!peaks || !doc) return false
    const ranges = adding.heardRanges(peaks, 60, it.src_in, it.src_out)
    const kept = ranges.reduce((n, [a, b]) => n + b - a, 0)
    if (!ranges.length || it.src_out - it.src_in - kept < 0.15) return false
    edit(adding.withoutPauses(doc, it, ranges), { reveal: id })
    return true
  }

  function repeatToEnd(id: string) {
    const it = liveItem(id)
    if (state.timeline && it?.kind === 'audio') edit(adding.repeatToEnd(state.timeline, it))
  }

  /** Give every other text of the same kind, or all captions, this one's look. */
  function matchTexts(id: string) {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (!state.timeline) return
    if (it?.kind === 'text') edit(adding.matchTexts(state.timeline, it))
    else if (isCaptions(it)) edit(adding.matchCaptions(state.timeline, it))
  }

  /** Put clips and pictures into the video, behind the shot at the playhead unless told where. */
  function addClips(mediaIds: number[], after?: string | null) {
    if (!mediaIds.length) return
    const behind = after === undefined ? shotAtPlayhead()?.id ?? null : after
    const made = adding.addClips(mediaIds, behind)
    // With the order set by hand, a new shot follows the one it was put behind there too.
    editAndSelect(made.change, made.ids[0])
  }

  /** Put a picture or clip on top of the shot at the playhead. */
  function addLayer(mediaId: number) {
    const over = shotAtPlayhead()
    if (!over || !mediaId) return
    const made = adding.addLayer(mediaId, over.id)
    editAndSelect(made.change, made.id)
  }

  /** Show a picture on top that was put in by hand over the whole video, or over the shot at the playhead. */
  function layerThrough(id: string, through: boolean) {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (isLayer(it)) edit(adding.layerThrough(it, through, shotAtPlayhead()?.id ?? null), { reveal: id })
  }

  function addWords() {
    const over = shotAtPlayhead()
    if (!over || !state.timeline) return
    const made = adding.addWords(state.timeline, over.id)
    editAndSelect(made.change, made.id, 'words')
  }

  function addGraphic(type: string, settings: Record<string, unknown>, label?: string) {
    const over = shotAtPlayhead()
    if (!over || !state.timeline) return
    const made = adding.addGraphic(over.id, type, settings, label)
    editAndSelect(made.change, made.id)
  }

  function addTemplate(name: string, params: Record<string, unknown>, first: string) {
    const over = shotAtPlayhead()
    if (!over || !state.timeline) return
    const made = adding.addTemplate(over.id, name, params, first)
    editAndSelect(made.change, made.id)
  }

  function addSound(mediaId: number) {
    const made = adding.addSound(mediaId, state.t >= (state.timeline?.duration || 0) - 0.1 ? 0 : frameFloor(state.t, state.timeline?.fps || 24))
    editAndSelect(made.change, made.id, null, it => { if (it.kind === 'audio') void settleSound(it) })
  }

  /**
   * A sound just added comes in at a level that suits it: music low, lower still
   * with a voice in the video, an effect plain to hear. Cut off by the end, it fades out there.
   */
  async function settleSound(it: AudioItem) {
    const group = `add:${it.id}`
    // Music starts with the video, wherever it was put in; a line or an effect belongs to what is seen with it.
    const total = state.timeline?.duration || 0
    const early = isBed(it) && it.start < total ? it.start : 0
    if (early > 0) edit(e => setOverride(e, it.id, 'shift', -early), { group })
    const on = isBed(it) ? null : adding.shotFor(state.timeline, it.start, !isSpoken(it))
    if (on) edit(e => setOverride(e, it.id, 'on', on), { group })
    const heard = Math.min((it.media_duration || 0) - it.src_in, total - it.start + early)
    if ((it.media_duration || 0) > it.src_in + heard + 0.5) edit(e => setOverride(e, it.id, 'fade_out', Math.min(1.5, heard / 3)), { group })
    const level = await api.fetchLoudness([it.media_id]).then(l => l[it.media_id]).catch(() => null)
    const now = allItems(state.timeline).find(i => i.id === it.id)
    if (level == null || now?.kind !== 'audio' || now.gain_db) return
    const gain = adding.settledGain(state.timeline, now, level)
    if (gain) edit(e => setOverride(e, it.id, 'gain_db', gain), { group })
  }

  /** Seconds the video fades to black at its end; 0 for none. */
  function setEndFade(seconds: number) {
    edit(e => setParam(e, END_FADE, Math.round(seconds * 100) / 100), { group: 'end-fade' })
  }

  function swapClip(id: string, mediaId: number) {
    const it = allItems(state.timeline).find(i => i.id === id)
    if (!state.timeline || !it || !('slot' in it)) return
    edit(adding.swapClip(state.timeline, it as VisualItem | AudioItem, mediaId), { reveal: id, replay: id })
  }

  /** Downloads under way: what of the picture they were asked for no version has yet, and the version that has the rest. */
  const held = new Set<{ now: Held }>()

  /** Save the changes (or `only` those a download was asked for) as the next version, or (`asNew`) as a video of its own, leaving this one as it was. The editor goes on over what was saved. */
  async function saveVersion(note = '', asNew = false, only?: Held): Promise<api.SavedVersion | null> {
    if (state.saving) return null
    if (!only) await coming
    // A download goes on when its editor is gone, over the version it is at; the draft is another editor's then.
    const gone = disposed
    // The server lets go of the stored draft with a save: not of one nobody has seen.
    if (!gone && session.unread && !await readDraft()) throw new Error('The stored draft could not be read')
    const submitted = only?.edits ?? state.draft
    if (state.saving || !hasEdits(submitted)) return null
    if (draftTimer) { clearTimeout(draftTimer); draftTimer = null }
    // Stored first: should it fail, or never answer, it is all there, whoever looks for it.
    if (!gone && session.unsent) store(toStore())
    state.saving = session.saving = true
    submittedNow = submitted
    if (!gone) session.history = closeStep(session.history)
    const { base } = session.history
    try {
      // The stored draft goes with it only when it holds just what is saved, asked right as it is sent: any other one stays, and is read without what the version has.
      await session.storing
      const token = !gone && session.written && sameEdits(session.written.left, submitted) ? session.written.token : null
      const saved = await api.saveVersion(only?.media ?? mediaNow(), { edits: submitted, note, chat_id: opts.chatId(), as_new_asset: asNew, draft: token })
      if (asNew) await session.storing
      // What was changed while it was saved is over the version saved, and so are the steps back.
      for (const h of held) h.now = heldAfter(h.now, submitted, base, saved.media_id)
      // Another version was opened meanwhile: what was left here was stored as it was.
      if (disposed) return saved
      if (session.written) session.written = session.written.token === token ? null : { ...session.written, left: rebaseEdits(session.written.left, submitted, session.history.base) }
      session.draft = state.draft = rebaseEdits(state.draft, submitted, session.history.base)
      session.history = rebaseHistory(session.history, submitted)
      session.draftMedia = saved.media_id
      // The original is as it was: the new video has what was going on here.
      const [asset, written] = [assetNow(), session.written]
      if (asNew) moveSession(sessionKey(asset, mediaNow()), sessionKey(saved.asset_id, saved.media_id))
      version = { media: saved.media_id, asset: saved.asset_id }
      if (asNew) {
        // What is left goes to the new video first, and only then from the original.
        submittedNow = null
        const left = toStore()
        Object.assign(session, { written: null, unsent: hasEdits(left) })
        if (session.unsent) store(left)
        if (asset != null && written) void Promise.resolve(!session.unsent || session.storing).then(ok => ok && api.deleteDraft(asset, written.token)).catch(() => {})
      }
      savedHere.add(saved.media_id)
      void refresh()
      return saved
    } finally {
      submittedNow = null
      state.saving = session.saving = false
      // Only what has not been stored yet is: another window may have written since.
      if (!disposed && session.unsent) scheduleDraftSave()
    }
  }
  /** What is being saved right now. */
  let submittedNow: Edits | null = null

  /** The media that is what is on screen now, saved first where it is not; null when it could not be. */
  async function savedMedia(save: (what: Held) => Promise<unknown>): Promise<number | null> {
    await coming
    const h = { now: { edits: state.draft, media: mediaNow() } }
    held.add(h)
    try {
      while (hasEdits(h.now.edits)) if (!await save(h.now)) return null
      return h.now.media
    } finally { held.delete(h) }
  }

  function dispose() {
    // Changes still waiting to be stored are stored now: nothing is written once this is gone.
    if (draftTimer) clearTimeout(draftTimer)
    if (session.unsent) session.draft = toStore()
    // What is on its way already need not go twice; should it not arrive, the next editor has it from here.
    if (session.unsent && !session.unread && session.draft && !(sending && sameEdits(sending, session.draft))) store(session.draft)
    if (typingTimer) clearTimeout(typingTimer)
    if (retryTimer) clearTimeout(retryTimer)
    window.removeEventListener('online', online)
    disposed = true
    frames.dispose()
    said.stop()
    stopShuttle()
    player.value?.destroy()
    player.value = null
  }

  // ---- selection and transport ---------------------------------------------------------

  /** Something else was picked before what is being made was there: it comes without being picked. */
  function letCome() {
    if (reveal && reveal === arriving?.id) reveal = null
    arriving = null
    if (asking) asking.pick = false
    state.making = !!asking
  }

  function select(id: string | null, focus: 'transition' | null = null) {
    letCome()
    state.keys = []
    state.selected = id
    state.picked = []
    state.focus = id ? focus : null
  }

  /** Pick exactly these; `first` is the one the panel is about. */
  function pickThese(ids: string[], first = ids[0]) {
    select(first)
    if (ids.length > 1) state.picked = ids
  }

  /** Pick what is one thing on the picture: any part of a template picks all of it. */
  function pickThing(id: string) {
    const it = items.value.find(i => i.id === id)
    if (it) pickThese(thingOf(state.timeline, it), id)
  }

  /** Add a thing on the picture to what is picked, or take it out. Shots and sounds, which have no place there, are let go of. */
  function pickThingAlso(id: string) {
    const it = items.value.find(i => i.id === id)
    if (!it) return
    const now = selectedItems.value.filter(isOnPicture).map(i => i.id)
    const all = thingOf(state.timeline, it)
    // While only some parts of a template are picked, each of its parts is by itself.
    const parts = now.some(i => all.includes(i)) && !all.every(i => now.includes(i)) ? [id] : all
    const next = parts.every(i => now.includes(i)) ? now.filter(i => !parts.includes(i)) : [...now, ...parts.filter(i => !now.includes(i))]
    if (!next.length) return select(shotAt(state.timeline, state.t)?.id ?? null)
    pickThese(next, next.includes(state.selected!) ? state.selected! : next[0])
  }

  /** Pick another part beside the selected one: it alone, or (`range`) everything up to it on the same track. */
  function pickAlso(id: string, range = false) {
    letCome()
    const rows = rowsOf(state.timeline)
    // What is on the picture goes together, whichever track it is on.
    const together: TimelineItem[] = [...rows.overlay, ...rows.text]
    const row = (range ? Object.values(rows) as TimelineItem[][] : [together, rows.main, rows.audio]).find(r => r.some(i => i.id === id))
    if (!row || !row.some(i => i.id === state.selected)) return select(id)
    const now = state.picked.length ? state.picked : [state.selected!]
    const at = (x: string | null) => row.findIndex(i => i.id === x)
    let next: string[]
    if (range) {
      const [a, b] = [at(state.selected), at(id)].sort((x, y) => x - y)
      next = row.slice(a, b + 1).map(i => i.id)
    } else next = now.includes(id) ? now.filter(x => x !== id) : [...now, id]
    if (next.length < 2) return select(next[0] ?? id)
    if (!next.includes(state.selected!)) state.selected = next[0]
    state.picked = next
    state.focus = null
  }

  /** Every shot, or everything on the track of the selected part. */
  function pickAll() {
    letCome()
    const rows = rowsOf(state.timeline)
    const row = (Object.values(rows) as TimelineItem[][]).find(r => r.some(i => i.id === state.selected)) || rows.main
    if (row.length < 2) return
    if (!row.some(i => i.id === state.selected)) state.selected = row[0].id
    state.picked = row.map(i => i.id)
    state.focus = null
  }

  function seek(t: number) {
    player.value?.seek(t)
    if (!player.value?.playing) frames.focus(t)
    if (!player.value?.playing) state.t = Math.max(0, Math.min(t, state.timeline?.duration || 0))
  }

  /** The playhead goes to `t`, and what is selected stays selected wherever that is. */
  function visit(t: number) {
    pause()
    visited = Math.max(0, Math.min(t, state.timeline?.duration || 0))
    seek(visited)
  }

  function togglePlayback() {
    stopShuttle()
    player.value?.toggle()
  }

  /** Paused, n frames from the frame the playhead is in. */
  function stepFrames(n: number) {
    stopShuttle()
    player.value?.pause()
    const fps = state.timeline?.fps || 24
    seek(stepFramesFrom(state.t, fps, n))
  }

  function stepSeconds(s: number) {
    stopShuttle()
    player.value?.pause()
    const fps = state.timeline?.fps || 24
    seek(frameFloor(Math.max(0, state.t + s), fps))
  }

  function jumpCut(dir: 1 | -1) {
    stopShuttle()
    player.value?.pause()
    seek(nextCut(state.timeline, state.t, dir))
  }

  /** To a time in the video, stopped there; past its end is its end. */
  function goTo(t: number) {
    pause()
    seek(Math.min(t, state.timeline?.duration || 0))
  }

  // J plays backward by stepping the paused picture: the clips cannot run in reverse.
  let shuttleRaf = 0
  function shuttleBack() {
    player.value?.pause()
    if (shuttleRaf) return
    let last = performance.now()
    const step = (now: number) => {
      const t = Math.max(0, state.t - (now - last) / 1000)
      last = now
      seek(t)
      shuttleRaf = t > 0 ? requestAnimationFrame(step) : 0
    }
    shuttleRaf = requestAnimationFrame(step)
  }
  function stopShuttle() {
    if (shuttleRaf) cancelAnimationFrame(shuttleRaf)
    shuttleRaf = 0
  }
  function play() {
    stopShuttle()
    void player.value?.play()
  }
  function pause() {
    stopShuttle()
    player.value?.pause()
  }

  /** Play these parts again and again, from their start; none to go on as before. */
  function loopParts(ids: string[]) {
    state.loopParts = ids
    if (!player.value) return
    player.value.range = loopRange.value
    if (loopRange.value) { seek(loopRange.value[0]); play() }
  }
  const loopRange = computed<[number, number] | null>(() => {
    const parts = items.value.filter(i => state.loopParts.includes(i.id))
    return parts.length ? [Math.min(...parts.map(p => p.start)), Math.max(...parts.map(itemEnd))] : null
  })
  watch(loopRange, range => { if (player.value) player.value.range = range })

  function setLoop(value: boolean) {
    state.loopParts = []
    state.loop = value
    if (player.value) player.value.loop = value
  }

  function setMuted(value: boolean) {
    state.muted = value
    if (player.value) player.value.muted = value
  }

  function setVolume(value: number) {
    state.volume = value
    if (player.value) player.value.volume = value
  }

  return {
    state, session, player, frames, peek, peekAt, items, selectedItem, selectedItems, pickThing, pickThingAlso, pickAlso, pickAll, removeSelected, dirty, canUndo, canRedo,
    handNow, paramNow, keyDrag, live, goesOn, locked, editing, allHere, savedMedia, sheetItems, pickKeys, pickedKeys, editKeys, removeKeys,
    load, refresh, edit, undo, redo, reset, remove, restore, removeTemplate, restoreTemplate, moveItem, revealItem, pickTake, saveVersion, dispose, select, seek, visit,
    trimmable, trimToPlayhead, matchTexts, repeatToEnd, evenSound, tighten, splitAt, split, splitAtCuts, duplicate, copy, paste, separateSound, said, uncaptioned, addCaptions, loopParts, loopRange, addClips, addLayer, layerThrough, addWords, addGraphic, addTemplate, addSound, swapClip, setEndFade,
    togglePlayback, setMuted, setVolume, setLoop, stepFrames, stepSeconds, jumpCut, goTo, shuttleBack, stopShuttle, play, pause,
  }
}

export type ProductionEditor = ReturnType<typeof createProductionEditor>

const EDITOR_KEY: InjectionKey<ProductionEditor> = Symbol('productionEditor')
export const provideEditor = (editor: ProductionEditor) => provide(EDITOR_KEY, editor)
export function useEditor(): ProductionEditor {
  const editor = inject(EDITOR_KEY)
  if (!editor) throw new Error('useEditor outside a video timeline')
  return editor
}
