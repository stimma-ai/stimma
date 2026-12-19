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
  return { overrides, takes, params: isObject(src.params) ? { ...src.params } : {} }
}

export function hasEdits(e: Edits | null | undefined): boolean {
  if (!e) return false
  return Object.values(e.overrides).some(ov => Object.keys(ov).length > 0)
    || Object.keys(e.takes).length > 0
    || Object.keys(e.params).length > 0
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
  return {
    overrides,
    takes: { ...base.takes, ...over.takes },
    params: { ...base.params, ...over.params },
  }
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
  return { overrides, takes, params }
}
