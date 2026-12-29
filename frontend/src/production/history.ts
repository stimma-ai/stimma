// Undo and redo over hand edits, as plain data. Each step is one gesture: the
// draft before it and after it. A burst of the same kind of change (a scrub,
// typing) joins the step before it. Steps survive a saved version by being
// restated over the new saved edits.
import type { Edits } from './types'
import { diffPaths, getPath, pathKey, patchEdits, pathsOf, rebaseEdits, type EditPath } from './edits.ts'

export interface Step { before: Edits; after: Edits; group: string | null; at: number }

export interface History {
  undo: Step[]
  redo: Step[]
  /** For each path a gesture added to the draft: the value in effect before it (null: the program's). */
  base: Record<string, unknown>
}

/** Changes of the same group closer together than this are one step. */
export const JOIN_MS = 1200
const LIMIT = 200

export function emptyHistory(): History {
  return { undo: [], redo: [], base: {} }
}

/**
 * Record one change. `valueOf` gives the value in effect for a path before
 * the change, for the paths the draft did not hold yet.
 */
export function record(h: History, before: Edits, after: Edits, opts: { group?: string | null; now?: number; valueOf?: (p: EditPath) => unknown } = {}): History {
  const now = opts.now ?? Date.now()
  const group = opts.group ?? null
  const base = { ...h.base }
  for (const p of diffPaths(before, after)) {
    const key = pathKey(p)
    if (getPath(before, p) === undefined && !(key in base)) {
      const v = opts.valueOf?.(p)
      base[key] = v === undefined ? null : v
    }
  }
  const top = h.undo[h.undo.length - 1]
  if (group && top && top.group === group && now - top.at < JOIN_MS) {
    return { undo: [...h.undo.slice(0, -1), { ...top, after, at: now }], redo: [], base }
  }
  return { undo: [...h.undo, { before, after, group, at: now }].slice(-LIMIT), redo: [], base }
}

/** What comes next is a step of its own, however soon. */
export function closeStep(h: History): History {
  const top = h.undo[h.undo.length - 1]
  return top?.group ? { ...h, undo: [...h.undo.slice(0, -1), { ...top, group: null }] } : h
}

export function undoStep(h: History, current: Edits): { history: History; draft: Edits } | null {
  const step = h.undo[h.undo.length - 1]
  if (!step) return null
  return {
    history: { ...h, undo: h.undo.slice(0, -1), redo: [...h.redo, { ...step, group: null }] },
    draft: patchEdits(current, step.after, step.before),
  }
}

export function redoStep(h: History, current: Edits): { history: History; draft: Edits } | null {
  const step = h.redo[h.redo.length - 1]
  if (!step) return null
  return {
    history: { ...h, redo: h.redo.slice(0, -1), undo: [...h.undo, { ...step, group: null }] },
    draft: patchEdits(current, step.before, step.after),
  }
}

/** What a download was asked for: the changes no version has yet, and the version that has the rest. */
export interface Held { edits: Edits; media: number }
/** The same after `submitted` was saved as `media`: one that had all of it in a version already stays with that one. */
export function heldAfter(h: Held, submitted: Edits, base: History['base'], media: number): Held {
  return pathsOf(h.edits).length ? { edits: rebaseEdits(h.edits, submitted, base), media } : h
}

/** Every step restated over the saved edits that now include `submitted`. */
export function rebaseHistory(h: History, submitted: Edits): History {
  const move = (s: Step): Step => ({ ...s, before: rebaseEdits(s.before, submitted, h.base), after: rebaseEdits(s.after, submitted, h.base) })
  const base = { ...h.base }
  for (const p of pathsOf(submitted)) {
    const v = getPath(submitted, p)
    base[pathKey(p)] = v === undefined ? null : v
  }
  return { undo: h.undo.map(move), redo: h.redo.map(move), base }
}
