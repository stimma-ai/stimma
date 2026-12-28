// Hand edits as plain data. Every operation returns a new object and never
// mutates its input, so a draft can be compared with what was sent.
//
// The draft is layered over the edits saved in the version: a key in the draft
// wins, a missing key falls through to the saved one, and a key set to null
// takes the item back to what the program asked for.
import type { Edits, Override, OverrideKey } from './types'

export function emptyEdits(): Edits {
  return { overrides: {}, takes: {}, params: {} }
}

/** The parts of a draft that hold what was added by hand; absent when there is nothing. */
const HAND_ADDED = ['added', 'clips'] as const

const isObject = (v: unknown): v is Record<string, any> => !!v && typeof v === 'object' && !Array.isArray(v)

/** Whatever came off the wire, as a well-formed draft. */
export function normalizeEdits(raw: unknown): Edits {
  const src = isObject(raw) ? raw : {}
  const overrides: Record<string, Override> = {}
  if (isObject(src.overrides)) {
    for (const [id, ov] of Object.entries(src.overrides)) if (isObject(ov)) overrides[id] = { ...ov }
  }
  const takes: Record<string, string> = {}
  if (isObject(src.takes)) for (const [slot, take] of Object.entries(src.takes)) if (typeof take === 'string') takes[slot] = take
  const out: Edits = { overrides, takes, params: isObject(src.params) ? { ...src.params } : {} }
  for (const key of HAND_ADDED) if (isObject(src[key]) && Object.keys(src[key]).length) out[key] = { ...src[key] } as any
  if (Array.isArray(src.order)) out.order = src.order.filter((id: unknown): id is string => typeof id === 'string')
  else if (src.order === null) out.order = null
  return out
}

export function hasEdits(e: Edits | null | undefined): boolean {
  if (!e) return false
  return Object.values(e.overrides).some(ov => Object.keys(ov).length > 0)
    || Object.keys(e.takes).length > 0
    || Object.keys(e.params).length > 0
    || e.order !== undefined
    || HAND_ADDED.some(key => Object.keys(e[key] || {}).length > 0)
}

function withOverride(e: Edits, id: string, change: (ov: Override) => Override): Edits {
  const next = change({ ...(e.overrides[id] || {}) })
  const overrides = { ...e.overrides }
  if (Object.keys(next).length) overrides[id] = next
  else delete overrides[id]
  return { ...e, overrides }
}

/** Set one property of one item. `undefined` drops it from the draft. */
export function setOverride<K extends OverrideKey>(e: Edits, id: string, key: K, value: Override[K] | undefined): Edits {
  return withOverride(e, id, ov => {
    if (value === undefined) delete ov[key]
    else ov[key] = value
    return ov
  })
}

/**
 * Undo hand changes on one item. A change made in this draft is dropped; one
 * that came saved with the version is turned back to the program's value.
 */
export function undoOverride(e: Edits, id: string, keys: readonly string[]): Edits {
  return withOverride(e, id, ov => {
    for (const key of keys as OverrideKey[]) {
      if (ov[key] !== undefined && ov[key] !== null) delete ov[key]
      else ov[key] = null
    }
    return ov
  })
}

export function chooseTake(e: Edits, slot: string, takeId: string | undefined): Edits {
  const takes = { ...e.takes }
  if (takeId === undefined) delete takes[slot]
  else takes[slot] = takeId
  return { ...e, takes }
}

/** Set the main track's order by hand: a list, null for the program's, undefined to drop it from the draft. */
export function setOrder(e: Edits, order: string[] | null | undefined): Edits {
  const next = { ...e }
  if (order === undefined) delete next.order
  else next.order = order === null ? null : [...order]
  return next
}

/** Set one thing added by hand (an item, or a slot's clips): null takes a saved one back, undefined drops it from the draft. */
export function setAdded<K extends 'added' | 'clips'>(e: Edits, key: K, id: string, value: NonNullable<Edits[K]>[string] | undefined): Edits {
  const values = { ...(e[key] || {}) } as Record<string, unknown>
  if (value === undefined) delete values[id]
  else values[id] = value
  const next = { ...e }
  if (Object.keys(values).length) next[key] = values as any
  else delete next[key]
  return next
}

export function setParam(e: Edits, name: string, value: unknown): Edits {
  const params = { ...e.params }
  if (value === undefined) delete params[name]
  else params[name] = value
  return { ...e, params }
}

/** Drop the hand edits that no longer match anything in the program. */
export function discardOrphans(e: Edits, orphans: ReadonlyArray<{ id: string; keys: readonly string[] }>): Edits {
  let next = e
  for (const o of orphans) {
    const keys = o.keys?.length ? o.keys : Object.keys(e.overrides[o.id] || {})
    next = undoOverride(next, o.id, keys)
  }
  return next
}

/** `over` layered on `base`, key by key: how the server reads a draft over saved edits. */
export function mergeEdits(base: Edits, over: Edits): Edits {
  const overrides: Record<string, Override> = {}
  for (const id of new Set([...Object.keys(base.overrides), ...Object.keys(over.overrides)])) {
    const merged = { ...(base.overrides[id] || {}), ...(over.overrides[id] || {}) }
    if (Object.keys(merged).length) overrides[id] = merged
  }
  const out: Edits = {
    overrides,
    takes: { ...base.takes, ...over.takes },
    params: { ...base.params, ...over.params },
  }
  for (const key of HAND_ADDED) if (base[key] || over[key]) out[key] = { ...(base[key] || {}), ...(over[key] || {}) } as any
  const order = over.order !== undefined ? over.order : base.order
  if (order !== undefined) out.order = order
  return out
}

export function sameEdits(a: Edits, b: Edits): boolean {
  return stableJson(a) === stableJson(b)
}

function stableJson(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(stableJson).join(',')}]`
  if (isObject(v)) return `{${Object.keys(v).sort().map(k => `${JSON.stringify(k)}:${stableJson(v[k])}`).join(',')}}`
  return JSON.stringify(v)
}

/**
 * What `current` adds over `submitted`: the hand edits made while a version was
 * being saved, which the new version does not have yet.
 */
export function editsSince(current: Edits, submitted: Edits): Edits {
  const overrides: Record<string, Override> = {}
  for (const [id, ov] of Object.entries(current.overrides)) {
    const before = (submitted.overrides[id] || {}) as Record<string, unknown>
    const changed = Object.fromEntries(Object.entries(ov).filter(([k, v]) => stableJson(v) !== stableJson(before[k])))
    if (Object.keys(changed).length) overrides[id] = changed as Override
  }
  const takes = Object.fromEntries(Object.entries(current.takes).filter(([k, v]) => submitted.takes[k] !== v))
  const params = Object.fromEntries(Object.entries(current.params).filter(([k, v]) => stableJson(v) !== stableJson(submitted.params[k])))
  const out: Edits = { overrides, takes, params }
  for (const key of HAND_ADDED) {
    const added = Object.fromEntries(Object.entries(current[key] || {}).filter(([k, v]) => stableJson(v) !== stableJson((submitted[key] || {})[k])))
    if (Object.keys(added).length) out[key] = added as any
  }
  if (current.order !== undefined && stableJson(current.order) !== stableJson(submitted.order)) out.order = current.order
  return out
}

// ---- paths: one stored value each --------------------------------------------------------

/** One stored value in a draft: an item's property, a slot's take, a knob, an added item, a slot's added clips, or the order. */
export type EditPath = readonly ['o', string, string] | readonly ['t', string] | readonly ['p', string] | readonly ['added', string] | readonly ['clips', string] | readonly ['order']

export const pathKey = (p: EditPath) => JSON.stringify(p)

export function getPath(e: Edits, p: EditPath): unknown {
  if (p[0] === 'o') return (e.overrides[p[1]] as Record<string, unknown> | undefined)?.[p[2]]
  if (p[0] === 't') return e.takes[p[1]]
  if (p[0] === 'p') return e.params[p[1]]
  if (p[0] === 'added' || p[0] === 'clips') return e[p[0]]?.[p[1]]
  return e.order
}

/** Set one stored value; undefined drops it from the draft. */
export function setPath(e: Edits, p: EditPath, value: unknown): Edits {
  if (p[0] === 'o') return setOverride(e, p[1], p[2] as OverrideKey, value as any)
  if (p[0] === 't') {
    const takes = { ...e.takes }
    if (value === undefined) delete takes[p[1]]
    else takes[p[1]] = value as string
    return { ...e, takes }
  }
  if (p[0] === 'p') return setParam(e, p[1], value)
  if (p[0] === 'added' || p[0] === 'clips') return setAdded(e, p[0], p[1], value as any)
  return setOrder(e, value as string[] | null | undefined)
}

export function pathsOf(e: Edits): EditPath[] {
  const out: EditPath[] = []
  for (const [id, ov] of Object.entries(e.overrides)) for (const k of Object.keys(ov)) out.push(['o', id, k])
  for (const slot of Object.keys(e.takes)) out.push(['t', slot])
  for (const name of Object.keys(e.params)) out.push(['p', name])
  for (const key of HAND_ADDED) for (const id of Object.keys(e[key] || {})) out.push([key, id])
  if (e.order !== undefined) out.push(['order'])
  return out
}

/** The stored values that differ between two drafts. */
export function diffPaths(a: Edits, b: Edits): EditPath[] {
  const seen = new Map<string, EditPath>()
  for (const p of [...pathsOf(a), ...pathsOf(b)]) seen.set(pathKey(p), p)
  return [...seen.values()].filter(p => stableJson(getPath(a, p)) !== stableJson(getPath(b, p)))
}

/** The fade at the end of the video, kept beside the knobs. */
export const END_FADE = '@end_fade'
/** The video's size by hand, [width, height], kept there too. */
export const SHAPE = '@shape'

const NO_CHANGE_AT_ZERO = new Set(['in_delta', 'out_delta', 'dur_delta', 'freeze', 'shift'])

/**
 * The draft without what changes nothing: a value put back to what was in
 * effect before the draft (`base`, by path; null is the program's own).
 */
export function tidyEdits(e: Edits, base: Readonly<Record<string, unknown>>): Edits {
  let next = e
  for (const p of pathsOf(e)) {
    const key = pathKey(p)
    if (!(key in base)) continue
    const value = getPath(e, p)
    const was = base[key]
    const none = (v: unknown) => v == null || (v === 0 && (p[0] === 'o' ? NO_CHANGE_AT_ZERO.has(p[2]) : p[0] === 'p' && p[1] === END_FADE))
    if (stableJson(value) === stableJson(was) || (none(value) && none(was))) next = setPath(next, p, undefined)
  }
  // The take a trim was made on says nothing once there is no trim.
  for (const [id, ov] of Object.entries(next.overrides)) {
    if (ov.trim_take && base[pathKey(['o', id, 'trim_take'])] == null && !['in_delta', 'out_delta', 'freeze'].some(k => (ov as any)[k] != null)) next = setOverride(next, id, 'trim_take', undefined)
  }
  return next
}

/** `current` with what changed from `from` to `to` applied: undo and redo of one step. */
export function patchEdits(current: Edits, from: Edits, to: Edits): Edits {
  let next = current
  for (const p of diffPaths(from, to)) next = setPath(next, p, getPath(to, p))
  return next
}

/**
 * A draft made over the old saved edits, restated over the new ones after
 * `submitted` was saved into a version. `base` holds, for paths the draft
 * added, the value in effect before it did (null: the program's).
 */
export function rebaseEdits(draft: Edits, submitted: Edits, base: Readonly<Record<string, unknown>>): Edits {
  let next = draft
  for (const p of pathsOf(submitted)) {
    if (getPath(next, p) === undefined) {
      const was = base[pathKey(p)]
      next = setPath(next, p, was === undefined ? null : was)
    }
    if (stableJson(getPath(next, p)) === stableJson(getPath(submitted, p))) next = setPath(next, p, undefined)
  }
  return next
}
