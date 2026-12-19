// Where the person is in a video's editor, kept outside any component so it
// survives the editor being built again: the chat view mounts a new stage
// across a width breakpoint, and a saved version moves the stage to new media.
// Keyed by the video's asset, so every version of it shares one session.
import { reactive } from 'vue'
import { emptyHistory, type History } from './history'
import type { Edits } from './types'

export interface EditorSession {
  t: number
  selected: string | null
  focus: 'transition' | null
  /** Pixels per second on the strip; null until the strip first fits the video. */
  pps: number | null
  /** The strip still fits the whole video in view: it fits again when its room changes, until a zoom. */
  fitted: boolean
  scrollLeft: number
  history: History
  /** The last length of each item's transition, for when a cut becomes one again. */
  transitionLengths: Record<string, number>
  /** The draft as last edited, and the media it is over: newer than the stored one while that is being saved. */
  draft: Edits | null
  draftMedia: number | null
}

const sessions = new Map<string, EditorSession>()

export function sessionKey(assetId: number | null | undefined, mediaId: number): string {
  return assetId != null ? `asset:${assetId}` : `media:${mediaId}`
}

export function sessionFor(key: string): EditorSession {
  let s = sessions.get(key)
  if (!s) {
    s = reactive({ t: 0, selected: null, focus: null, pps: null, fitted: true, scrollLeft: 0, history: emptyHistory(), transitionLengths: {}, draft: null, draftMedia: null }) as EditorSession
    sessions.set(key, s)
  }
  return s
}

/** Forget every session (tests). */
export function clearSessions() {
  sessions.clear()
}
