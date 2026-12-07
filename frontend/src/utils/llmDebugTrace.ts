/**
 * Shared types, pure filtering/formatting helpers, clipboard fallback, and API fetchers
 * for the unified ToolView Developer Mode LLM Debug Panel (Fluent, ToolView Agent, Prompt Improver).
 */

import {
  formatDuration,
  formatTraceTime,
  formatTraceTimestamp,
  isErrorStatus,
  previewText,
  type FluentTraceRuntimeSession,
  type TraceCallStatus,
} from './fluentSessionTrace.ts'

export {
  formatDuration,
  formatTraceTime,
  formatTraceTimestamp,
  isErrorStatus,
  previewText,
  type FluentTraceRuntimeSession,
  type TraceCallStatus,
}

export type LlmDebugTab = 'fluent' | 'agent' | 'improver'

export interface DebugSessionSidebarItem {
  sessionId: string
  chatId: number | null
  status: 'live' | 'ended' | 'unassigned'
  runningCount: number
  statsParts: string[]
  errorCount: number
  driver: string | null
  model: string | null
  createdAt: string | null
  endedAt: string | null
}

/**
 * Copy text to clipboard with a legacy hidden-textarea `execCommand('copy')` fallback
 * for non-HTTPS origins (such as Tailscale HTTP dev URLs).
 */
export async function writeClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fall through to legacy textarea copy
  }
  if (typeof document === 'undefined') return false
  try {
    const el = document.createElement('textarea')
    el.value = text
    el.setAttribute('readonly', '')
    el.style.position = 'fixed'
    el.style.top = '-9999px'
    el.style.left = '-9999px'
    el.style.opacity = '0'
    document.body.appendChild(el)
    el.focus()
    el.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(el)
    return ok
  } catch {
    return false
  }
}

export function statusBadgeClass(status: TraceCallStatus | string): string {
  const base = 'font-mono text-[10px] px-1.5 py-px rounded shrink-0'
  switch (status) {
    case 'completed':
      return `${base} bg-emerald-500/15 text-emerald-600 dark:text-emerald-400`
    case 'running':
      return `${base} bg-amber-500/15 text-amber-600 dark:text-amber-400`
    case 'error':
    case 'timeout':
      return `${base} bg-red-500/15 text-red-500 dark:text-red-400`
    case 'stale':
    case 'canceled':
      return `${base} bg-overlay-subtle text-content-muted`
    default:
      return `${base} bg-overlay-subtle text-content-tertiary`
  }
}

export function sessionStatusBadgeClass(status: 'live' | 'ended' | 'unassigned'): string {
  if (status === 'live') return 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
  if (status === 'ended') return 'bg-overlay-subtle text-content-tertiary'
  return 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
}

export function sessionStatusLabel(status: 'live' | 'ended' | 'unassigned', verbose = false): string {
  if (status === 'live') return verbose ? 'Live session' : 'Live'
  if (status === 'ended') return 'Ended'
  return 'Pre-session'
}

// ---------------------------------------------------------------------------
// ToolView Agent trace types & helpers
// ---------------------------------------------------------------------------

export interface AgentToolCallTrace {
  tool_call_id: string
  name: string
  arguments_raw: string | null
  arguments: Record<string, unknown> | unknown[] | null
  result: string | null
  is_error: boolean
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
}

export interface AgentTraceTurn {
  turn_id: string
  chat_id: number
  turn_index: number
  user_item_id: number | null
  user_text: string | null
  model_text: string | null
  context_text: string | null
  status: TraceCallStatus
  refused: boolean
  driver: string | null
  model: string | null
  vendor_session_id: string | null
  tool_calls: AgentToolCallTrace[]
  response_text: string | null
  error: string | null
  error_code: string | null
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
  source: 'memory' | 'db' | 'memory+db'
}

export interface AgentTraceSession {
  chat_id: number
  session_id: string
  status: 'live' | 'ended'
  created_at: string | null
  updated_at: string | null
  touched_at: string | null
  ended_at: string | null
  project_id: number | null
  driver: string | null
  model: string | null
  turn_count: number
  tool_call_count: number
  error_count: number
  running_count: number
  runtime_sessions: FluentTraceRuntimeSession[]
  turns: AgentTraceTurn[]
}

export interface AgentTraceResponse {
  scope_key: string
  profile_id: string
  system_prompt: string
  live_session_id: string | null
  live_chat_id: number | null
  sessions: AgentTraceSession[]
}

export type AgentTurnFilter = 'all' | 'tools' | 'error'

export function filterAgentTurns(
  turns: readonly AgentTraceTurn[],
  filter: AgentTurnFilter = 'all',
): AgentTraceTurn[] {
  if (filter === 'all') return [...turns]
  if (filter === 'tools') return turns.filter((t) => (t.tool_calls?.length ?? 0) > 0)
  if (filter === 'error') {
    return turns.filter(
      (t) => isErrorStatus(t.status) || t.refused || (t.tool_calls || []).some((tc) => tc.is_error),
    )
  }
  return [...turns]
}

export function formatToolArgs(tc: Pick<AgentToolCallTrace, 'arguments' | 'arguments_raw'>): string {
  if (tc.arguments !== null && tc.arguments !== undefined) {
    try {
      return JSON.stringify(tc.arguments, null, 2)
    } catch {
      // fall through
    }
  }
  if (tc.arguments_raw) {
    try {
      return JSON.stringify(JSON.parse(tc.arguments_raw), null, 2)
    } catch {
      return tc.arguments_raw
    }
  }
  return '{}'
}

// ---------------------------------------------------------------------------
// Prompt Improver trace types & helpers
// ---------------------------------------------------------------------------

export interface ImproverTraceCall {
  call_id: string
  seq: number
  op: string
  label: string
  mode: string | null
  level: string | null
  target_language: string | null
  target_model: string | null
  status: TraceCallStatus
  attempt: number
  driver: string | null
  provider: string | null
  model: string | null
  system_prompt: string | null
  input_prompt: string | null
  request_text: string | null
  image_count: number
  response_text: string | null
  raw_response_text: string | null
  error: string | null
  error_code: string | null
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
}

export interface ImproverTraceResponse {
  scope_key: string
  profile_id: string
  total_count: number
  error_count: number
  running_count: number
  calls: ImproverTraceCall[]
}

export type ImproverFilter = 'all' | 'improve' | 'translate' | 'ideogram' | 'error'

export function filterImproverCalls(
  calls: readonly ImproverTraceCall[],
  filter: ImproverFilter = 'all',
): ImproverTraceCall[] {
  if (filter === 'all') return [...calls]
  if (filter === 'improve') return calls.filter((c) => c.op === 'improve' || c.op === 'improve_translate')
  if (filter === 'translate') return calls.filter((c) => c.op === 'translate' || c.op === 'improve_translate')
  if (filter === 'ideogram') return calls.filter((c) => c.op === 'ideogram_json')
  if (filter === 'error') return calls.filter((c) => isErrorStatus(c.status))
  return [...calls]
}

export interface ImproverOpBadge {
  label: string
  className: string
}

export function improverOpBadge(op: string): ImproverOpBadge {
  const base = 'px-1.5 py-0.5 rounded font-mono text-[10px] font-semibold shrink-0'
  switch (op) {
    case 'improve':
      return { label: 'Improve', className: `${base} bg-accent/15 text-accent` }
    case 'improve_translate':
      return { label: 'Improve + Translate', className: `${base} bg-purple-500/15 text-purple-600 dark:text-purple-400` }
    case 'translate':
      return { label: 'Translate', className: `${base} bg-sky-500/15 text-sky-600 dark:text-sky-400` }
    case 'ideogram_json':
      return { label: 'Ideogram JSON', className: `${base} bg-amber-500/15 text-amber-600 dark:text-amber-400` }
    default:
      return { label: op || 'Call', className: `${base} bg-overlay-subtle text-content-secondary` }
  }
}
