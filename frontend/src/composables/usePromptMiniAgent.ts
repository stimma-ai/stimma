import { getCurrentScope, onScopeDispose, ref } from 'vue'
import axios from 'axios'
import { devModeRef } from '../appConfig.js'
import { afterAgentTool, coEditedText, isPromptCleared, screenEditsSince, type CoEditedText, type ScreenEdit } from '../utils/promptAgentScreenEdits.ts'

/**
 * Prompt-editor mini-agent loop driver.
 *
 * The backend (`POST /api/prompt/agent/step`) is stateless: it decides the next
 * assistant message + tool calls. This composable owns the running conversation
 * and executes tool calls against the frontend via the injected `runTool` — the
 * agent operates the screen with parity to the user.
 *
 * One call to `send()` = one "run": snapshot once for undo, then loop
 * step → execute tools → step until the model returns a text reply with no more
 * tool calls (or we hit the iteration cap).
 */

export interface AgentToolCall {
  id: string
  name: string
  arguments: string // raw JSON string
}

export interface AgentMessage {
  role: 'user' | 'assistant' | 'tool'
  content?: string | null
  tool_calls?: { id: string; type: 'function'; function: { name: string; arguments: string } }[]
  tool_call_id?: string
  /** Display-only reasoning trace; stripped before sending back to the model. */
  thinking?: string | null
  /** On a user turn: what the user changed by hand since the agent last acted. */
  screen_edits?: ScreenEdit[]
}

/** Dev-mode diagnostic trace attached to a failed/refused step (see backend
 *  AgentStepResponse.debug) — resolved model/api_base, the full message list
 *  sent to the LLM, the raw response text, and an error classification. */
export interface AgentDebugTrace {
  model?: string
  api_base?: string
  messages?: { role: string; content: string | null }[]
  raw_response?: string | null
  error_type?: string | null
}

export interface MiniAgentContext {
  /** Compact, live snapshot of the editor screen. Refreshed every step. */
  getStateContext: () => Record<string, any>
  /** Execute one tool against the frontend; return a short result string. */
  runTool: (name: string, args: any) => Promise<string> | string
  /** Called once at the start of each run (e.g. reset per-run snapshot state). */
  onRunStart?: () => void
  /** Called before each tool executes — lets the host snapshot lazily so that
   *  non-mutating tools (undo/redo/search) don't trigger an undo entry. */
  onBeforeTool?: (name: string) => void
  /** Project the editor is scoped to, so its model override applies. */
  getProjectId?: () => number | null
}

const MAX_ITERATIONS = 8
const CLEAR_COMMANDS = new Set(['/clear', '/reset'])

export function newSessionId(): string {
  const rand = (globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2))
  return `prompt-editor-${rand}`
}

export function usePromptMiniAgent(ctx: MiniAgentContext) {
  const messages = ref<AgentMessage[]>([])
  const running = ref(false)
  const error = ref<string | null>(null)
  // Discriminator for the last error, e.g. 'subscription_required' — lets the
  // UI show a CTA beside the error instead of folding the remedy into the
  // error string itself. Null for anything not specifically classified.
  const errorCode = ref<string | null>(null)
  const lastReply = ref<string>('')
  // Debug trace for the last failed/refused step (dev mode only — see
  // AgentDebugTrace). Cleared at the start of every run.
  const lastDebugTrace = ref<AgentDebugTrace | null>(null)
  // Stable id for the whole conversation (caching + trace grouping); a new
  // conversation (/clear) gets a fresh id.
  const sessionId = ref<string>(newSessionId())
  // Whether a step went out under this id: on a plan that keeps conversations,
  // the server holds one for it until we say it's over.
  let started = false

  function endConversation(): void {
    if (!started) return
    started = false
    void axios.post('/api/prompt/agent/end', { session_id: sessionId.value }).catch(() => {})
  }

  // Messages typed while a run is in flight queue here and fire in order, so the
  // user can rapid-fire type/enter/type/enter and everything settles out.
  const pending: string[] = []
  let draining = false

  // The co-edited text as the agent last knew it, so a turn can say what the
  // user changed by hand in between. Null until there's a conversation to edit
  // against.
  let seenText: CoEditedText | null = null

  function clearHistory(): void {
    pending.length = 0
    messages.value = []
    seenText = null
    error.value = null
    errorCode.value = null
    lastReply.value = ''
    endConversation()
    sessionId.value = newSessionId()
  }

  // The screen going away ends the conversation too.
  if (getCurrentScope()) onScopeDispose(endConversation)

  async function send(text: string): Promise<void> {
    const trimmed = text.trim()
    if (!trimmed) return

    // Easter-egg slash command: start fresh (also clears any queued messages).
    if (CLEAR_COMMANDS.has(trimmed.toLowerCase())) {
      clearHistory()
      lastReply.value = '🧹 Fresh start — conversation cleared.'
      return
    }

    pending.push(trimmed)
    if (draining) return // a drain loop is already running; it'll pick this up

    draining = true
    running.value = true
    try {
      while (pending.length) {
        await runOne(pending.shift() as string)
      }
    } finally {
      running.value = false
      draining = false
    }
  }

  async function runOne(text: string): Promise<void> {
    error.value = null
    errorCode.value = null
    lastDebugTrace.value = null

    // Reset per-run state (the host snapshots lazily via onBeforeTool).
    ctx.onRunStart?.()

    // Capture the screen state ONCE per turn. If we re-read it on every loop
    // step, the model would see its own just-applied edits as the current state
    // and report them as "already set". Tools still operate on live state.
    const stateForTurn = ctx.getStateContext()

    const seenBeforeTurn = seenText
    const textForTurn = coEditedText(stateForTurn)
    const screenEdits = seenBeforeTurn ? screenEditsSince(seenBeforeTurn, textForTurn) : []
    seenText = textForTurn

    // Emptying the prompt by hand is starting over, and the only copy of the old
    // text left is in this conversation. Asking the model not to restore it isn't
    // reliable, so don't send it. The turn still carries the edit: without it, a
    // bare description in an empty conversation reads as a request to generate.
    if (screenEdits.some(isPromptCleared)) {
      messages.value = []
      sessionId.value = newSessionId()
    }

    // The conversation can be started over while this run is waiting on the model
    // or a tool. What it was doing no longer applies, so it stops at the next chance.
    const conversation = sessionId.value
    const startedOver = () => sessionId.value !== conversation

    // A transport failure must not become permanent conversation history. If
    // the provider rejects this turn (most notably for a stale context-window
    // setting), restore the pre-turn wire history so Retry is actually a retry
    // instead of making the oversized request larger every time.
    const turnStart = messages.value.length
    messages.value.push({
      role: 'user',
      content: text,
      ...(screenEdits.length ? { screen_edits: screenEdits } : {}),
    })

    try {
      for (let iter = 0; iter < MAX_ITERATIONS; iter++) {
        // Send only the wire fields — never the display-only thinking trace.
        const wireHistory = messages.value.map((m) => ({
          role: m.role,
          content: m.content,
          ...(m.tool_calls ? { tool_calls: m.tool_calls } : {}),
          ...(m.tool_call_id ? { tool_call_id: m.tool_call_id } : {}),
          ...(m.screen_edits ? { screen_edits: m.screen_edits } : {}),
        }))
        started = true
        const resp = await axios.post('/api/prompt/agent/step', {
          conversation_history: wireHistory,
          state_context: stateForTurn,
          session_id: sessionId.value,
          debug: devModeRef.value,
          project_id: ctx.getProjectId?.() ?? null,
        })
        if (startedOver()) return
        const data = resp.data as {
          message: string
          tool_calls: AgentToolCall[]
          thinking?: string | null
          refused?: boolean
          debug?: AgentDebugTrace | null
        }
        const toolCalls = data.tool_calls || []

        messages.value.push({
          role: 'assistant',
          content: data.message || null,
          thinking: data.thinking || null,
          tool_calls: toolCalls.length
            ? toolCalls.map((tc) => ({
                id: tc.id,
                type: 'function' as const,
                function: { name: tc.name, arguments: tc.arguments },
              }))
            : undefined,
        })

        if (toolCalls.length === 0) {
          if (data.refused) {
            lastDebugTrace.value = data.debug || null
            error.value = data.message || 'The assistant declined this request.'
            return
          }
          lastReply.value = data.message || ''
          return
        }

        for (const tc of toolCalls) {
          if (startedOver()) return
          let result: string
          const textBeforeTool = coEditedText(ctx.getStateContext())
          try {
            let args: any = {}
            if (tc.arguments) {
              try {
                args = JSON.parse(tc.arguments)
              } catch {
                args = {}
              }
            }
            ctx.onBeforeTool?.(tc.name)
            result = await ctx.runTool(tc.name, args)
          } catch (e: any) {
            result = `Error: ${e?.message || String(e)}`
          }
          if (startedOver()) return
          messages.value.push({ role: 'tool', tool_call_id: tc.id, content: result ?? 'ok' })
          if (seenText) seenText = afterAgentTool(seenText, textBeforeTool, coEditedText(ctx.getStateContext()))
        }
      }
      lastReply.value = 'Stopped after too many steps. Try a more specific instruction.'
    } catch (e: any) {
      if (startedOver()) return
      messages.value.splice(turnStart)
      seenText = seenBeforeTurn
      lastDebugTrace.value = e?.response?.data?.detail?.debug || null
      errorCode.value = e?.response?.data?.detail?.code || null
      error.value =
        e?.response?.data?.detail?.message ||
        e?.response?.data?.detail ||
        e?.message ||
        'Agent request failed'
    }
  }

  return { messages, running, error, errorCode, lastReply, lastDebugTrace, send, clearHistory }
}
