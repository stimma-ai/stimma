import assert from 'node:assert/strict'
import test from 'node:test'
import {
  filterAgentTurns,
  filterImproverCalls,
  formatToolArgs,
  improverOpBadge,
  sessionStatusLabel,
  type AgentTraceTurn,
  type ImproverTraceCall,
} from './llmDebugTrace.ts'

function makeTurn(overrides: Partial<AgentTraceTurn>): AgentTraceTurn {
  return {
    turn_id: 'turn-1',
    chat_id: 1,
    turn_index: 1,
    user_item_id: 10,
    user_text: 'Add rain',
    model_text: 'Add rain',
    context_text: null,
    status: 'completed',
    refused: false,
    driver: 'openai',
    model: 'gpt-5-mini',
    vendor_session_id: null,
    tool_calls: [],
    response_text: 'Done',
    error: null,
    error_code: null,
    started_at: '2026-12-07T15:00:00.000000Z',
    ended_at: '2026-12-07T15:00:01.000000Z',
    duration_ms: 1000,
    source: 'memory+db',
    ...overrides,
  }
}

function makeImproverCall(overrides: Partial<ImproverTraceCall>): ImproverTraceCall {
  return {
    call_id: 'imp-1',
    seq: 1,
    op: 'improve',
    label: 'Improve (fill)',
    mode: 'prose',
    level: 'fill',
    target_language: null,
    target_model: null,
    status: 'completed',
    attempt: 1,
    driver: 'openai',
    provider: 'openai',
    model: 'gpt-5-mini',
    system_prompt: 'System',
    input_prompt: 'cat',
    request_text: 'cat',
    image_count: 0,
    response_text: 'A ginger cat on a warm rooftop',
    raw_response_text: null,
    error: null,
    error_code: null,
    started_at: '2026-12-07T15:00:00.000000Z',
    ended_at: '2026-12-07T15:00:00.500000Z',
    duration_ms: 500,
    ...overrides,
  }
}

test('filterAgentTurns filters by tools and error/refusal/tool-error', () => {
  const turns: AgentTraceTurn[] = [
    makeTurn({ turn_id: 't1', status: 'completed', tool_calls: [] }),
    makeTurn({
      turn_id: 't2',
      status: 'completed',
      tool_calls: [{
        tool_call_id: 'tc1',
        name: 'set_prompt',
        arguments_raw: '{"prompt":"x"}',
        arguments: { prompt: 'x' },
        result: 'ok',
        is_error: false,
        started_at: null,
        ended_at: null,
        duration_ms: 12,
      }],
    }),
    makeTurn({
      turn_id: 't3',
      status: 'completed',
      tool_calls: [{
        tool_call_id: 'tc2',
        name: 'set_param',
        arguments_raw: '{}',
        arguments: {},
        result: 'Error: bad param',
        is_error: true,
        started_at: null,
        ended_at: null,
        duration_ms: 5,
      }],
    }),
    makeTurn({ turn_id: 't4', status: 'error', error: 'timeout' }),
    makeTurn({ turn_id: 't5', status: 'completed', refused: true }),
  ]

  assert.deepEqual(filterAgentTurns(turns, 'all').map((t) => t.turn_id), ['t1', 't2', 't3', 't4', 't5'])
  assert.deepEqual(filterAgentTurns(turns, 'tools').map((t) => t.turn_id), ['t2', 't3'])
  assert.deepEqual(filterAgentTurns(turns, 'error').map((t) => t.turn_id), ['t3', 't4', 't5'])
})

test('formatToolArgs pretty-prints structured or raw JSON and preserves malformed raw args', () => {
  assert.equal(formatToolArgs({ arguments: { a: 1 }, arguments_raw: '{"a":1}' }), '{\n  "a": 1\n}')
  assert.equal(formatToolArgs({ arguments: null, arguments_raw: '{"b":"two"}' }), '{\n  "b": "two"\n}')
  assert.equal(formatToolArgs({ arguments: null, arguments_raw: 'not-json' }), 'not-json')
  assert.equal(formatToolArgs({ arguments: null, arguments_raw: null }), '{}')
})

test('filterImproverCalls filters by op groups and error status', () => {
  const calls: ImproverTraceCall[] = [
    makeImproverCall({ call_id: 'c1', op: 'improve', status: 'completed' }),
    makeImproverCall({ call_id: 'c2', op: 'improve_translate', status: 'completed' }),
    makeImproverCall({ call_id: 'c3', op: 'translate', status: 'error', error: 'boom' }),
    makeImproverCall({ call_id: 'c4', op: 'ideogram_json', status: 'timeout', error: 'slow' }),
  ]

  assert.deepEqual(filterImproverCalls(calls, 'all').map((c) => c.call_id), ['c1', 'c2', 'c3', 'c4'])
  assert.deepEqual(filterImproverCalls(calls, 'improve').map((c) => c.call_id), ['c1', 'c2'])
  assert.deepEqual(filterImproverCalls(calls, 'translate').map((c) => c.call_id), ['c2', 'c3'])
  assert.deepEqual(filterImproverCalls(calls, 'ideogram').map((c) => c.call_id), ['c4'])
  assert.deepEqual(filterImproverCalls(calls, 'error').map((c) => c.call_id), ['c3', 'c4'])
})

test('improverOpBadge and sessionStatusLabel return expected labels', () => {
  assert.equal(improverOpBadge('improve').label, 'Improve')
  assert.equal(improverOpBadge('improve_translate').label, 'Improve + Translate')
  assert.equal(improverOpBadge('translate').label, 'Translate')
  assert.equal(improverOpBadge('ideogram_json').label, 'Ideogram JSON')
  assert.equal(sessionStatusLabel('live'), 'Live')
  assert.equal(sessionStatusLabel('live', true), 'Live session')
  assert.equal(sessionStatusLabel('ended'), 'Ended')
  assert.equal(sessionStatusLabel('unassigned'), 'Pre-session')
})
