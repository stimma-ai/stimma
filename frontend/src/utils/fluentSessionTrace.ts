/**
 * Types and pure timeline-building helpers for the Fluent Developer Mode session inspector.
 *
 * Groups sequential parent turns along the main spine and attaches ephemeral forks
 * to the exact parent turn index they branched from (including turn-0 pre-parent forks
 * and out-of-range/unattached forks so no call is ever hidden).
 */

export type TraceCallKind = 'parent' | 'fork'
export type TraceCallStatus = 'running' | 'completed' | 'error' | 'timeout' | 'stale' | 'canceled' | 'unknown'
export type TraceFilter = 'all' | 'parent' | 'fork' | 'error'

export interface FluentTraceRuntimeSession {
  id: number
  driver: string
  model: string | null
  vendor_session_id: string | null
  state: string
  created_at: string | null
  updated_at: string | null
}

export interface FluentTraceCall {
  call_id: string
  seq: number | null
  chat_id: number | null
  kind: TraceCallKind
  op: string
  label: string
  status: TraceCallStatus
  turn_index: number | null
  parent_turn_index: number | null
  forked: boolean
  fork_mode: string | null
  fork_reason: string | null
  driver: string | null
  model: string | null
  vendor_session_id?: string | null
  request_system: string | null
  request_text: string | null
  system_prompt_override: string | null
  image_count: number
  response_text: string | null
  error: string | null
  error_code: string | null
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
  source: 'memory' | 'db' | 'memory+db'
}

export interface FluentTraceSession {
  chat_id: number | null
  session_id: string
  status: 'live' | 'ended' | 'unassigned'
  created_at: string | null
  updated_at: string | null
  touched_at: string | null
  ended_at: string | null
  project_id: number | null
  driver: string | null
  model: string | null
  parent_count: number
  fork_count: number
  error_count: number
  running_count: number
  has_reconstructed_turns: boolean
  runtime_sessions: FluentTraceRuntimeSession[]
  calls: FluentTraceCall[]
}

export interface FluentSessionTraceResponse {
  scope_key: string
  profile_id: string
  system_prompt: string
  live_session_id: string | null
  live_chat_id: number | null
  sessions: FluentTraceSession[]
}

export interface TimelineNode {
  key: string
  /** Parent turn on the main spine, or null for pre-parent (turn 0) / unattached fork clusters. */
  parent: FluentTraceCall | null
  /** 1-based parent turn index, 0 for forks before any parent turn, or null if unindexed. */
  anchorTurn: number | null
  /** Ephemeral fork calls branching off at this point in the conversation. */
  forks: FluentTraceCall[]
  /** True when the parent turn itself matches the active filter (false = shown as compact branch context). */
  parentMatchesFilter: boolean
}

export function isErrorStatus(status: TraceCallStatus | string | null | undefined): boolean {
  return status === 'error' || status === 'timeout' || status === 'stale'
}

export function callMatchesFilter(call: FluentTraceCall, filter: TraceFilter): boolean {
  if (filter === 'all') return true
  if (filter === 'parent') return call.kind === 'parent'
  if (filter === 'fork') return call.kind === 'fork'
  if (filter === 'error') return isErrorStatus(call.status)
  return true
}

/**
 * Arrange a session's flat call list into a conversation spine with branching fork clusters.
 */
export function buildSessionTimeline(
  calls: readonly FluentTraceCall[],
  filter: TraceFilter = 'all',
): TimelineNode[] {
  const indexedParents: FluentTraceCall[] = []
  const unindexedParents: FluentTraceCall[] = []
  const forksByAnchor = new Map<number, FluentTraceCall[]>()
  const unattachedForks: FluentTraceCall[] = []

  for (const call of calls) {
    if (call.kind === 'parent') {
      if (typeof call.turn_index === 'number' && call.turn_index > 0) {
        indexedParents.push(call)
      } else {
        unindexedParents.push(call)
      }
    } else if (typeof call.parent_turn_index === 'number' && call.parent_turn_index >= 0) {
      const list = forksByAnchor.get(call.parent_turn_index)
      if (list) list.push(call)
      else forksByAnchor.set(call.parent_turn_index, [call])
    } else {
      unattachedForks.push(call)
    }
  }

  indexedParents.sort((a, b) => (a.turn_index ?? 0) - (b.turn_index ?? 0))

  const rawNodes: Omit<TimelineNode, 'parentMatchesFilter'>[] = []

  const turnZeroForks = forksByAnchor.get(0)
  if (turnZeroForks && turnZeroForks.length > 0) {
    rawNodes.push({
      key: 'pre-parent',
      parent: null,
      anchorTurn: 0,
      forks: turnZeroForks,
    })
    forksByAnchor.delete(0)
  }

  for (const parent of indexedParents) {
    const idx = parent.turn_index!
    const forks = forksByAnchor.get(idx) ?? []
    forksByAnchor.delete(idx)
    rawNodes.push({
      key: parent.call_id,
      parent,
      anchorTurn: idx,
      forks,
    })
  }

  // Remaining forks anchored to parent turns outside the retained parent window.
  const leftoverAnchors = [...forksByAnchor.keys()].sort((a, b) => a - b)
  for (const anchor of leftoverAnchors) {
    const forks = forksByAnchor.get(anchor) ?? []
    if (forks.length > 0) {
      rawNodes.push({
        key: `anchor-${anchor}`,
        parent: null,
        anchorTurn: anchor,
        forks,
      })
    }
  }

  if (unattachedForks.length > 0) {
    rawNodes.push({
      key: 'unattached-forks',
      parent: null,
      anchorTurn: null,
      forks: unattachedForks,
    })
  }

  for (const parent of unindexedParents) {
    rawNodes.push({
      key: parent.call_id,
      parent,
      anchorTurn: null,
      forks: [],
    })
  }

  const out: TimelineNode[] = []
  for (const node of rawNodes) {
    const parentMatchesFilter = node.parent ? callMatchesFilter(node.parent, filter) : false
    const filteredForks = node.forks.filter((f) => callMatchesFilter(f, filter))
    if (parentMatchesFilter || filteredForks.length > 0) {
      out.push({
        ...node,
        forks: filteredForks,
        parentMatchesFilter,
      })
    }
  }
  return out
}

export function humanizeForkReason(reason: string | null | undefined): string | null {
  if (!reason) return null
  if (reason === 'parent_busy') return 'Parent turn was running; seeded with prior transcript'
  if (reason === 'no_parent_session') return 'No active vendor session on parent yet'
  if (reason === 'no_parent_history') return 'No prior parent turns in this session'
  if (reason === 'missing_transcript') return 'Parent vendor transcript file missing'
  if (reason === 'different_store') return 'Parent session used a different ACP store'
  if (reason === 'acp_fork_unsupported') return 'ACP harness declined native fork; fell back to seeded prompt'
  if (reason === 'seeded_fallback') return 'Fell back to seeded prompt'
  if (reason.startsWith('stale:')) return `Parent vendor session stale (${reason.slice(6)})`
  if (reason.startsWith('native_fork_failed:')) return `Native fork failed (${reason.slice(19)})`
  return reason
}

export interface ForkModeBadge {
  label: string
  detail: string | null
  tone: 'good' | 'info' | 'warn' | 'muted'
}

export function forkModeBadge(call: FluentTraceCall): ForkModeBadge {
  switch (call.fork_mode) {
    case 'native_fork':
      return {
        label: 'Native fork',
        detail: 'Forked vendor session directly (preserves KV cache)',
        tone: 'good',
      }
    case 'prefix_snapshot':
      return {
        label: 'Prefix snapshot',
        detail: 'Replayed parent prefix in-process without mutating parent history',
        tone: 'info',
      }
    case 'seeded_fallback':
      return {
        label: 'Seeded fallback',
        detail: humanizeForkReason(call.fork_reason) ?? 'Seeded with parent history',
        tone: 'warn',
      }
    case 'fresh':
      return {
        label: 'Fresh fork',
        detail: humanizeForkReason(call.fork_reason) ?? 'No prior parent history',
        tone: 'muted',
      }
    case 'isolated_stream':
      return {
        label: 'Streaming',
        detail: 'Isolated parallel stream (own system prompt, no parent history)',
        tone: 'good',
      }
    case 'isolated':
      return {
        label: 'Isolated',
        detail: 'Isolated parallel call (own system prompt, no parent history)',
        tone: 'info',
      }
    default:
      return call.forked
        ? { label: 'Forked', detail: null, tone: 'good' }
        : { label: 'Isolated', detail: humanizeForkReason(call.fork_reason), tone: 'muted' }
  }
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  const sec = ms / 1000
  if (sec < 60) return `${sec.toFixed(sec < 10 ? 2 : 1)}s`
  const mins = Math.floor(sec / 60)
  const rem = Math.round(sec % 60)
  return `${mins}m ${rem}s`
}

export function formatTraceTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function formatTraceTimestamp(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString([], {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

export function previewText(text: string | null | undefined, maxLen = 140): string {
  if (!text) return ''
  const oneLine = text.replace(/\s+/g, ' ').trim()
  if (oneLine.length <= maxLen) return oneLine
  return `${oneLine.slice(0, maxLen - 1)}…`
}
