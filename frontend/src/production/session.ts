// Where the person is in a video's editor, kept outside any component so it
// survives the editor being built again: the chat view mounts a new stage
// across a width breakpoint, and a saved version moves the stage to new media.
// Keyed by the video's asset, so every version of it shares one session.
import { reactive, ref } from 'vue'
import { emptyHistory, type History } from './history'
import type { Edits, TimelineItem } from './types'

export interface EditorSession {
  t: number
  selected: string | null
  focus: 'transition' | null
  /** Pixels per second on the strip; null until the strip first fits the video. */
  pps: number | null
  /** The strip still fits the whole video in view: it fits again when its room changes, until a zoom. */
  fitted: boolean
  scrollLeft: number
  scrollTop: number
  /** The editor is open, not only the player. */
  editing: boolean
  history: History
  /** The last length of each item's transition, for when a cut becomes one again. */
  transitionLengths: Record<string, number>
  /** The draft as last edited, and the media it is over: newer than the stored one while that is being saved. */
  draft: Edits | null
  draftMedia: number | null
  /** The stored draft could not be read yet: until it is, nothing is written over it. */
  unread: boolean
  /** The draft here has changes the stored one has not. */
  unsent: boolean
  /** How many changes there have been: whether one came after what was sent. */
  changes: number
  /** The last writing of it on its way, and whether it got there: whoever reads it waits for that. */
  storing: Promise<boolean> | null
  /** The stored writing of it as far as is known here: its name, and what of it is in no version yet. */
  written: { token: string; left: Edits } | null
  /** A version is being saved: the others are only watched until it is. */
  saving: boolean
  /** The offer to take a flat video apart was turned down. */
  flatSeen: boolean
  /** The parts last copied, as they were then. */
  copied: TimelineItem[]
  /** While a change is on its way: those parts as the video will have them. */
  copying: Promise<TimelineItem[]> | null
  /** The dope sheet is open under the tracks. */
  keyframes: boolean
  /** By track, what was silent before all of it was muted. */
  quietBefore: Map<string, Set<string>>
}

/** An editor went while a field in it was being typed in: until something is pressed again, letters are no shortcuts. */
export const typedAway = { on: false }

/** A video is being edited on screen: nothing else opens over its timeline by itself. */
export const videoEditorOnScreen = ref(false)

const sessions = new Map<string, EditorSession>()

export function sessionKey(assetId: number | null | undefined, mediaId: number): string {
  return assetId != null ? `asset:${assetId}` : `media:${mediaId}`
}

export function sessionFor(key: string): EditorSession {
  let s = sessions.get(key)
  if (!s) {
    s = reactive({ t: 0, selected: null, focus: null, pps: null, fitted: true, scrollLeft: 0, scrollTop: 0, editing: false, history: emptyHistory(), transitionLengths: {}, draft: null, draftMedia: null, unread: false, unsent: false, changes: 0, storing: null, written: null, saving: false, flatSeen: false, copied: [], copying: null, keyframes: false, quietBefore: new Map() }) as EditorSession
    sessions.set(key, s)
  }
  return s
}

/** What was going on at `from` goes on at `to`; whoever comes back to `from` starts anew. */
export function moveSession(from: string, to: string) {
  const s = sessions.get(from)
  if (!s || from === to) return
  sessions.set(to, s)
  sessions.delete(from)
}

/** Forget every session (tests). */
export function clearSessions() {
  sessions.clear()
}

/** What a message says about the video open beside it: the part selected in the editor is what "this" means. */
export function withVideoSelection<T extends { asset_id?: number | null } | null | undefined>(context: T): T {
  const s = context?.asset_id != null ? sessions.get(`asset:${context.asset_id}`) : null
  return s?.editing && s.selected ? { ...context, video_selected: s.selected } as T : context
}
