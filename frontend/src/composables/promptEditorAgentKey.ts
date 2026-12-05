import type { InjectionKey, Ref, ComputedRef } from 'vue'
import type { AgentMessage } from './usePromptMiniAgent'

/**
 * Shape of the object ToolView provides and AIPromptEditor injects.
 * Bundles the tool screen's assistant (send/running/error/lastReply/messages/
 * clearHistory/stop) with the coarse-grained undo controls so the feedback box
 * and Undo/Redo buttons drive the single shared system in ToolView.
 *
 * AIPromptEditor guards every access with optional chaining so it keeps working
 * standalone (e.g. flow context) when the inject is absent.
 */
export interface PromptEditorAgent {
  send: (text: string) => Promise<void>
  running: Ref<boolean>
  error: Ref<string | null>
  /** What kind of error the last one was (drives the remedy shown beside it). */
  errorCode: Ref<string | null>
  lastReply: Ref<string>
  /** A message that couldn't be sent, to put back in the composer (the panel empties it after). */
  unsent: Ref<string>
  messages: Ref<AgentMessage[]>
  clearHistory: () => void
  /** Stop the turn in flight. */
  stop: () => void
  /** Take a coarse-grained undo snapshot (used before pill-applied edits). */
  snapshot: () => void
  undo: () => void
  redo: () => void
  canUndo: ComputedRef<boolean>
  canRedo: ComputedRef<boolean>
}

export const PROMPT_EDITOR_AGENT_KEY: InjectionKey<PromptEditorAgent> = Symbol('promptEditorAgent')
