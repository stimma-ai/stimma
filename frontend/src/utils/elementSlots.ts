/**
 * Pure helpers for elements on a tool; useToolElements.ts drives them.
 *
 * An element never writes into the user's images: its checked images go out after the
 * user's at Run. Its LoRA is a normal row in the tool's LoRA list that the element keeps
 * track of (ElementLora), so the user's own rows are never touched.
 */

export interface ResolvedRef {
  element_asset_id: number
  member_key: string
  media_id: number
  /** The user checked it (it isn't the element's own pick). */
  pinned?: boolean
  file_hash?: string
  file_path?: string
  width?: number
  height?: number
  title?: string
}
export interface ResolvedLora { element_asset_id: number; lora_key: string; path: string; weight: number }

export type SlotItem = { mediaId?: number; path?: string; [k: string]: any }
export type LoraItem = { lora: string; weight: number; enabled: boolean }

/** The user's say over one of an element's images: checked (on) or unchecked (off). */
export interface ImageChoice { element_asset_id: number; key: string; state: 'on' | 'off' }

/**
 * An element's LoRA in the tool's list, and what the user did to it.
 * `prior`: the user already had it when the element came; it stays theirs (no tag, not removed).
 * `off`: the user switched it off; the element doesn't switch it back on.
 * `removed`: the user took it out of the list; the element doesn't put it back.
 */
export interface ElementLora {
  element_asset_id: number
  lora_key: string
  path: string
  weight: number
  prior?: boolean
  off?: boolean
  removed?: boolean
}

export interface RefKey { element_asset_id: number; member_key: string; pinned: boolean }

export const refId = (r: { element_asset_id: number; member_key?: string; key?: string }) =>
  `${r.element_asset_id}:${r.member_key ?? r.key}`

/**
 * What's checked now, in the order Run sends it (element by element, each element's
 * checks before its own picks). The user's checks take the room first; the element's
 * picks fill what's left, least relevant (last) dropped first. `bumped` are picks a
 * check just displaced, until the next plan accounts for it.
 */
export function checkedRefs(opts: {
  attached: number[]
  choices: ImageChoice[]
  members: Map<number, Set<string>>
  selected: ResolvedRef[]
  cap: number
  bumped?: Set<string>
}): RefKey[] {
  const { attached, choices, members, selected, bumped } = opts
  const cap = Math.max(0, opts.cap)
  const state = new Map(choices.map(c => [refId(c), c.state]))
  const pins: RefKey[] = []
  for (const id of attached) {
    for (const c of choices) {
      if (c.element_asset_id !== id || c.state !== 'on' || !members.get(id)?.has(c.key)) continue
      if (pins.length < cap) pins.push({ element_asset_id: id, member_key: c.key, pinned: true })
    }
  }
  const attachedSet = new Set(attached)
  const picks = selected
    .filter(r => !r.pinned && attachedSet.has(r.element_asset_id) && !state.has(refId(r)) && !bumped?.has(refId(r)))
    .slice(0, cap - pins.length)
    .map(r => ({ element_asset_id: r.element_asset_id, member_key: r.member_key, pinned: false }))
  const rank = new Map(attached.map((id, i) => [id, i]))
  return [...pins, ...picks]
    .map((r, i) => ({ r, i }))
    .sort((a, b) => ((rank.get(a.r.element_asset_id) ?? 0) - (rank.get(b.r.element_asset_id) ?? 0))
      || (Number(b.r.pinned) - Number(a.r.pinned)) || (a.i - b.i))
    .map(x => x.r)
}

/**
 * The check the user makes on an unchecked image: whether it takes, and which of the
 * elements' own picks it bumps when the tool is full. A user's check never bumps another
 * user's check or the user's own images: then it doesn't take (`full`).
 */
export function planCheck(opts: { assetId: number; checked: RefKey[]; userCount: number; max: number }):
  { ok: true; bump: RefKey | null } | { ok: false } {
  const { assetId, checked, userCount, max } = opts
  if (userCount + checked.length < max) return { ok: true, bump: null }
  const own = checked.filter(r => !r.pinned)
  if (userCount >= max || !own.length) return { ok: false }
  const bump = [...own].reverse().find(r => r.element_asset_id === assetId) ?? own[own.length - 1]
  return { ok: true, bump }
}

/**
 * The tool's LoRA list after a plan, and the element LoRAs tracked on it.
 *
 * A LoRA a plan switches on is appended once (unless the user already had it: `prior`).
 * After that it's the element's row: the user's weight stays, off and removed are
 * remembered. A row the element added that its plan no longer wants goes away (unless
 * the user switched it off, which is remembered). Elements no longer attached take
 * their rows with them.
 */
export function syncElementLoras(
  list: LoraItem[], tracked: ElementLora[], selected: ResolvedLora[], attached: number[],
): { list: LoraItem[]; tracked: ElementLora[] } {
  const attachedSet = new Set(attached)
  const wanted = new Set(selected.map(s => `${s.element_asset_id}:${s.path}`))
  let out = list
  const keep: ElementLora[] = []
  for (const t of tracked) {
    const gone = !attachedSet.has(t.element_asset_id)
    const unwanted = !wanted.has(`${t.element_asset_id}:${t.path}`) && !t.off && !t.removed
    if (gone || unwanted) {
      if (!t.prior && !t.removed) out = out.filter(l => l.lora !== t.path)
      continue
    }
    keep.push(t)
  }
  for (const s of selected) {
    if (!attachedSet.has(s.element_asset_id)) continue
    if (keep.some(t => t.element_asset_id === s.element_asset_id && t.path === s.path)) continue
    const prior = out.some(l => l.lora === s.path)
    keep.push({ element_asset_id: s.element_asset_id, lora_key: s.lora_key, path: s.path, weight: s.weight, prior })
    if (!prior) out = [...out, { lora: s.path, weight: s.weight, enabled: true }]
  }
  return { list: out, tracked: keep }
}

/** What the user did to the element's rows in the LoRA list: off, a new weight, or removed. */
export function observeLoraEdits(list: LoraItem[], tracked: ElementLora[]): ElementLora[] | null {
  let changed = false
  const next = tracked.flatMap(t => {
    if (t.removed || !t.path) return [t]
    const item = list.find(l => l.lora === t.path)
    let n: ElementLora
    if (!item) {
      if (t.prior) { changed = true; return [] }   // the user's own row, gone: nothing to remember
      n = { ...t, removed: true }
    } else {
      n = { ...t, weight: item.weight, off: !item.enabled || undefined }
      if (!n.off) delete n.off
    }
    if (JSON.stringify(n) !== JSON.stringify(t)) changed = true
    return [n]
  })
  return changed ? next : null
}

/** The rows the elements own (added, not the user's), for what a hop or a preset carries. */
export function elementOwnedLoraPaths(tracked: ElementLora[] | null | undefined): Set<string> {
  return new Set((tracked || []).filter(t => !t.prior && !t.removed && t.path).map(t => t.path))
}

/**
 * Shorter captions for an element's images: the comma-separated parts every title shares
 * at the start or the end are dropped ("Front, laughing, outfit 2" among "Front, …, outfit N"
 * shows "laughing"). Structural only: whole parts compared as written. A title that would
 * be left empty keeps its full text; titles with nothing in common stay as they are.
 */
export function shortCaptions(titles: string[]): string[] {
  const parts = titles.map(t => (t || '').split(',').map(p => p.trim()))
  const named = parts.filter((p, i) => titles[i]?.trim())
  if (named.length < 2) return titles.map(t => t || '')
  const width = named[0].length
  let keep: (p: string[]) => string[]
  if (named.every(p => p.length === width)) {
    // Titles built the same way ("Front, laughing, outfit 2"): drop every position all of
    // them share, wherever it sits.
    const shared = new Set<number>()
    for (let k = 0; k < width; k++) if (named.every(p => p[k] === named[0][k])) shared.add(k)
    if (!shared.size || shared.size === width) return titles.map(t => t || '')
    keep = p => p.filter((_s, k) => !shared.has(k))
  } else {
    const shortest = Math.min(...named.map(p => p.length))
    let head = 0
    while (head < shortest - 1 && named.every(p => p[head] === named[0][head])) head++
    let tail = 0
    while (tail < shortest - 1 - head && named.every(p => p[p.length - 1 - tail] === named[0][named[0].length - 1 - tail])) tail++
    if (!head && !tail) return titles.map(t => t || '')
    keep = p => p.slice(head, p.length - tail)
  }
  return titles.map((t, i) => {
    if (!t?.trim()) return t || ''
    return keep(parts[i]).join(', ') || t
  })
}

/**
 * The resolver's guidance as the prompt writer reads it. The resolver names each image
 * `{ref:N}` (N: its place in selected_refs); here each becomes "image K", K its place in
 * what Run sends: the user's `userCount` images first, then the elements' images (`sent`).
 * Matched by element and member, so the user's own copy of the same picture doesn't count.
 */
export function renderGuidance(
  guidance: string, selected: ResolvedRef[], userCount: number,
  sent: Array<{ element_asset_id: number; member_key: string }>,
): string {
  return guidance.replace(/\{ref:(\d+)\}/g, (_m, n, offset: number) => {
    const ref = selected[Number(n) - 1]
    const index = ref ? sent.findIndex(k => k.element_asset_id === ref.element_asset_id && k.member_key === ref.member_key) : -1
    const text = index >= 0 ? `image ${userCount + index + 1}` : 'a reference image'
    // At the start of a sentence it starts with a capital.
    return /(^|[.!?]\s+)$/.test(guidance.slice(0, offset)) ? text[0].toUpperCase() + text.slice(1) : text
  })
}

/** An element's image as one of Run's input images. */
export function slotItemFor(r: ResolvedRef): SlotItem {
  const path = r.file_path || ''
  return {
    path,
    filename: path.split('/').pop() || `${r.media_id}`,
    hash: r.file_hash,
    mediaId: r.media_id,
    width: r.width,
    height: r.height,
  }
}

/** What Remix gets back from an image's lineage (/config-from-media `elements`). */
export interface LineageElement {
  asset_id: number
  revision_id?: number | null
  name: string
  kind?: string
  media_id?: number | null
  refs?: Array<{ member_key: string; media_id?: number | null; pinned?: boolean }>
  loras?: string[]
  /** Member keys the user had unchecked. */
  unchecked?: string[]
}


/**
 * A recorded run's inputs and LoRAs without what its elements put on (Remix gives those back
 * to the elements). The elements' images went out after the user's, so they're taken off
 * the end; LoRAs by path.
 */
export function withoutElementInputs<S extends { media_id?: number | null; role?: string | null }, L>(
  sourceInputs: S[], loras: L[], lineage: LineageElement[] | null | undefined,
): { sourceInputs: S[]; loras: L[] } {
  const entries = Array.isArray(lineage) ? lineage : []
  const ids = entries.flatMap(e => (e.refs || []).map(r => r.media_id).filter((id): id is number => typeof id === 'number'))
  const inputs = [...sourceInputs]
  const pending = [...ids]
  for (let i = inputs.length - 1; i >= 0 && pending.length; i--) {
    const at = pending.lastIndexOf(inputs[i].media_id as number)
    if (inputs[i].role === 'start_image' || inputs[i].role === 'end_image' || at < 0) break
    pending.splice(at, 1)
    inputs.splice(i, 1)
  }
  const paths = new Set(entries.flatMap(e => e.loras || []))
  const keep = (l: any) => !paths.has(typeof l === 'string' ? l : l?.lora ?? l?.path ?? l?.name)
  return { sourceInputs: inputs, loras: paths.size ? loras.filter(keep) : loras }
}

/** A tool state without what belongs to one shot: the elements and the LoRA rows they added (presets). */
export function withoutElements<T extends Record<string, any>>(state: T): T {
  const tracked = state.elements && typeof state.elements === 'object' ? state.elements : {}
  // The first version tracked them as loraPicks.
  const owned = elementOwnedLoraPaths([...(Array.isArray(tracked.loras) ? tracked.loras : []), ...(Array.isArray(tracked.loraPicks) ? tracked.loraPicks.map((l: any) => ({ ...l, prior: !!l?.prior })) : [])])
  const out: any = { ...state }
  delete out.elements
  if (Array.isArray(out.loras) && owned.size) out.loras = out.loras.filter((l: any) => !owned.has(l?.lora))
  return out
}


/**
 * A preset's LoRA list, with the rows the attached elements own kept as they are now: a
 * preset is a tool setup and doesn't carry elements, so applying one leaves them alone.
 */
export function keepOwnedLoraRows(next: LoraItem[], current: LoraItem[], tracked: ElementLora[] | null | undefined): LoraItem[] {
  const owned = elementOwnedLoraPaths(tracked)
  if (!owned.size) return next
  return [...next.filter(l => !owned.has(l.lora)), ...current.filter(l => owned.has(l.lora))]
}

/**
 * The LoRA list when another shot's elements arrive (hop, Remix), after its LoRA list was
 * applied. Elements that stay keep their rows as this tool had them (weight, off; removed
 * stays out); rows of elements that leave go, unless the incoming shot brings that LoRA as
 * the user's own (`incoming`). Returns the list and the tracking that stays.
 */
export function restoredLoraRows(
  list: LoraItem[], tracked: ElementLora[], staying: number[], incoming: string[] = [],
): { list: LoraItem[]; keep: ElementLora[] } {
  const stay = new Set(staying)
  const theirs = new Set(incoming)
  const keep = tracked.filter(l => stay.has(l.element_asset_id))
  const leaving = new Set(tracked
    .filter(l => !stay.has(l.element_asset_id) && !l.prior && !l.removed && l.path && !theirs.has(l.path))
    .map(l => l.path))
  let out = list.filter(l => !leaving.has(l.lora))
  for (const t of keep) {
    if (t.prior || t.removed || !t.path) continue
    const row = { lora: t.path, weight: t.weight, enabled: !t.off }
    out = out.some(l => l.lora === t.path) ? out.map(l => (l.lora === t.path ? row : l)) : [...out, row]
  }
  return { list: out, keep }
}

/**
 * The holds handoffs (hop, Remix) put on resolving. Each takes its own; releasing one that
 * isn't held (twice, or after a newer handoff replaced nothing) does nothing. `release` says
 * whether that was the last hold, so the caller resolves once, when everything has landed.
 */
export function handoffHolds() {
  const open = new Set<number>()
  let next = 0
  return {
    take(): number { const id = ++next; open.add(id); return id },
    release(id: number): boolean { return open.delete(id) && open.size === 0 },
    held(): boolean { return open.size > 0 },
  }
}
