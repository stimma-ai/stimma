import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildSessionTimeline,
  forkModeBadge,
  formatDuration,
  humanizeForkReason,
  type FluentTraceCall,
} from './fluentSessionTrace.ts'

function makeCall(overrides: Partial<FluentTraceCall>): FluentTraceCall {
  return {
    call_id: 'call-1',
    seq: 1,
    chat_id: 10,
    kind: 'parent',
    op: 'slot_read',
    label: 'Read slot #1',
    status: 'completed',
    turn_index: 1,
    parent_turn_index: null,
    forked: false,
    fork_mode: null,
    fork_reason: null,
    driver: 'claude',
    model: 'claude-sonnet-4-6',
    request_system: null,
    request_text: 'prompt',
    system_prompt_override: null,
    image_count: 0,
    response_text: 'reply',
    error: null,
    error_code: null,
    started_at: '2026-12-06T12:00:00.000000Z',
    ended_at: '2026-12-06T12:00:00.500000Z',
    duration_ms: 500,
    source: 'memory',
    ...overrides,
  }
}

test('buildSessionTimeline attaches forks to their exact parent turn and preserves turn-0 and orphan forks', () => {
  const calls: FluentTraceCall[] = [
    makeCall({
      call_id: 'f0', seq: 1, kind: 'fork', op: 'finalize_improve', label: 'Improve (pre-parent)',
      turn_index: null, parent_turn_index: 0, fork_mode: 'fresh', fork_reason: 'no_parent_history',
    }),
    makeCall({ call_id: 'p1', seq: 2, kind: 'parent', op: 'slot_read', label: 'Read slot #1', turn_index: 1 }),
    makeCall({ call_id: 'p2', seq: 3, kind: 'parent', op: 'ages_check', label: 'Ages check', turn_index: 2 }),
    makeCall({
      call_id: 'f1', seq: 4, kind: 'fork', op: 'variant_write', label: 'Variants A',
      turn_index: null, parent_turn_index: 2, forked: true, fork_mode: 'native_fork',
    }),
    makeCall({
      call_id: 'f2', seq: 5, kind: 'fork', op: 'finalize_improve', label: 'Improve B',
      turn_index: null, parent_turn_index: 2, forked: false, fork_mode: 'seeded_fallback', fork_reason: 'parent_busy',
      status: 'error', error: 'overloaded',
    }),
    makeCall({
      call_id: 'f-orphan', seq: 6, kind: 'fork', op: 'finalize_translate', label: 'Translate old',
      turn_index: null, parent_turn_index: 9, forked: true, fork_mode: 'prefix_snapshot',
    }),
    makeCall({
      call_id: 'p-stale', seq: 7, kind: 'parent', op: 'slot_read', label: 'Stale read',
      turn_index: null, status: 'stale', error: 'Session rolled over',
    }),
  ]

  const all = buildSessionTimeline(calls, 'all')
  assert.equal(all.length, 5)
  assert.equal(all[0].key, 'pre-parent')
  assert.equal(all[0].anchorTurn, 0)
  assert.deepEqual(all[0].forks.map(f => f.call_id), ['f0'])

  assert.equal(all[1].parent?.call_id, 'p1')
  assert.deepEqual(all[1].forks, [])

  assert.equal(all[2].parent?.call_id, 'p2')
  assert.deepEqual(all[2].forks.map(f => f.call_id), ['f1', 'f2'])

  assert.equal(all[3].key, 'anchor-9')
  assert.equal(all[3].anchorTurn, 9)
  assert.deepEqual(all[3].forks.map(f => f.call_id), ['f-orphan'])

  assert.equal(all[4].parent?.call_id, 'p-stale')
  assert.equal(all[4].parentMatchesFilter, true)

  // Fork filter keeps parent p2 as compact branch context (parentMatchesFilter: false)
  const forksOnly = buildSessionTimeline(calls, 'fork')
  assert.deepEqual(forksOnly.map(n => n.key), ['pre-parent', 'p2', 'anchor-9'])
  assert.equal(forksOnly[1].parent?.call_id, 'p2')
  assert.equal(forksOnly[1].parentMatchesFilter, false)
  assert.deepEqual(forksOnly[1].forks.map(f => f.call_id), ['f1', 'f2'])

  // Error filter keeps p2 as context for failed fork f2, plus stale parent p-stale
  const errorsOnly = buildSessionTimeline(calls, 'error')
  assert.deepEqual(errorsOnly.map(n => n.key), ['p2', 'p-stale'])
  assert.equal(errorsOnly[0].parentMatchesFilter, false)
  assert.deepEqual(errorsOnly[0].forks.map(f => f.call_id), ['f2'])
  assert.equal(errorsOnly[1].parentMatchesFilter, true)

  // Parent filter omits forks
  const parentsOnly = buildSessionTimeline(calls, 'parent')
  assert.deepEqual(parentsOnly.map(n => n.parent?.call_id), ['p1', 'p2', 'p-stale'])
  assert.ok(parentsOnly.every(n => n.forks.length === 0))
})

test('forkModeBadge and humanizeForkReason explain each fork mode clearly', () => {
  const native = forkModeBadge(makeCall({ kind: 'fork', forked: true, fork_mode: 'native_fork' }))
  assert.equal(native.label, 'Native fork')
  assert.equal(native.tone, 'good')

  const snap = forkModeBadge(makeCall({ kind: 'fork', forked: true, fork_mode: 'prefix_snapshot' }))
  assert.equal(snap.label, 'Prefix snapshot')
  assert.equal(snap.tone, 'info')

  const iso = forkModeBadge(makeCall({ kind: 'fork', forked: false, fork_mode: 'isolated' }))
  assert.equal(iso.label, 'Isolated')
  assert.equal(iso.tone, 'info')

  const stream = forkModeBadge(makeCall({ kind: 'fork', forked: false, fork_mode: 'isolated_stream' }))
  assert.equal(stream.label, 'Streaming')
  assert.equal(stream.tone, 'good')

  const fallback = forkModeBadge(makeCall({
    kind: 'fork', forked: false, fork_mode: 'seeded_fallback', fork_reason: 'parent_busy',
  }))
  assert.equal(fallback.label, 'Seeded fallback')
  assert.equal(fallback.tone, 'warn')
  assert.match(fallback.detail ?? '', /Parent turn was running/)

  assert.match(humanizeForkReason('stale:model_changed') ?? '', /model_changed/)
  assert.equal(formatDuration(450), '450ms')
  assert.equal(formatDuration(1520), '1.52s')
  assert.equal(formatDuration(72000), '1m 12s')
})
