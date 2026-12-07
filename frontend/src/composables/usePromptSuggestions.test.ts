import assert from 'node:assert/strict'
import test from 'node:test'
import { effectScope, ref } from 'vue'
import { createPromptSuggestions } from './promptSuggestionsCore.ts'

test('usePromptSuggestions discards canceled responses instead of caching empty suggestions on A -> B -> A', async () => {
  const calls: string[] = []
  let firstA = true

  const post = async (_path: string, body: Record<string, unknown>) => {
    const prompt = String(body?.prompt ?? '')
    calls.push(prompt)
    if (prompt === 'prompt A' && firstA) {
      firstA = false
      return { data: { phrases: [], adds: [], canceled: true } }
    }
    return {
      data: {
        phrases: [{ from: 0, to: 6, text: 'prompt', kind: 'scene', way: 'detail', label: 'scene' }],
        adds: [],
      },
    }
  }

  const scope = effectScope()
  try {
    const prompt = ref('prompt A')
    const active = ref(true)
    const currentProfileId = ref<string | null>('p1')
    const api = scope.run(() =>
      createPromptSuggestions(
        { prompt, active },
        { currentProfileId, initialProfileId: 'p1', post },
      ),
    )!

    // First ask for A returns canceled: true (superseded by B)
    await api.suggestNow()
    assert.equal(api.answer.value, null)

    // Switch to B and get real suggestions
    prompt.value = 'prompt B'
    await api.suggestNow()
    assert.equal(api.answer.value?.text, 'prompt B')
    assert.equal(api.answer.value?.suggestions.phrases.length, 1)

    // Switch back to A: must NOT serve a cached empty result; must re-fetch and display suggestions
    prompt.value = 'prompt A'
    await api.suggestNow()
    assert.deepEqual(calls, ['prompt A', 'prompt B', 'prompt A'])
    assert.equal(api.answer.value?.text, 'prompt A')
    assert.equal(api.answer.value?.suggestions.phrases.length, 1)
  } finally {
    scope.stop()
  }
})

test('usePromptSuggestions does not reuse a superseded in-flight request on rapid overlapping A -> B -> A', async () => {
  const calls: string[] = []
  let resolveA1!: (value: unknown) => void
  const a1Promise = new Promise((resolve) => {
    resolveA1 = resolve
  })

  const post = async (_path: string, body: Record<string, unknown>) => {
    const prompt = String(body?.prompt ?? '')
    calls.push(prompt)
    if (prompt === 'prompt A' && calls.length === 1) {
      return a1Promise
    }
    return {
      data: {
        phrases: [{ from: 0, to: 6, text: prompt, kind: 'scene', way: 'detail', label: 'scene' }],
        adds: [],
      },
    }
  }

  const scope = effectScope()
  try {
    const prompt = ref('prompt A')
    const active = ref(true)
    const currentProfileId = ref<string | null>('p1')
    const api = scope.run(() =>
      createPromptSuggestions(
        { prompt, active },
        { currentProfileId, initialProfileId: 'p1', post },
      ),
    )!

    // Start A1 (remains in flight)
    const reqA1 = api.suggestNow()

    // Quickly switch to B while A1 is still pending
    prompt.value = 'prompt B'
    await api.suggestNow()
    assert.equal(api.answer.value?.text, 'prompt B')

    // Switch back to A BEFORE A1 resolves: must launch a fresh A2 request instead of reusing doomed A1
    prompt.value = 'prompt A'
    await api.suggestNow()
    assert.deepEqual(calls, ['prompt A', 'prompt B', 'prompt A'])
    assert.equal(api.answer.value?.text, 'prompt A')
    assert.equal(api.answer.value?.suggestions.phrases.length, 1)

    // Now A1 finally resolves with canceled: true; must not clobber A2
    resolveA1({ data: { phrases: [], adds: [], canceled: true } })
    await reqA1
    assert.equal(api.answer.value?.text, 'prompt A')
    assert.equal(api.answer.value?.suggestions.phrases.length, 1)
  } finally {
    scope.stop()
  }
})

test('usePromptSuggestions prevents a late A1 response from clearing A2 pending or publishing stale data', async () => {
  let resolveA1!: (value: unknown) => void
  let resolveA2!: (value: unknown) => void
  let aCount = 0

  const post = async (_path: string, body: Record<string, unknown>) => {
    const prompt = String(body?.prompt ?? '')
    if (prompt === 'prompt A') {
      aCount++
      if (aCount === 1) return new Promise((resolve) => { resolveA1 = resolve })
      return new Promise((resolve) => { resolveA2 = resolve })
    }
    return {
      data: {
        phrases: [{ from: 0, to: 8, text: 'prompt B', kind: 'scene', way: 'detail', label: 'B' }],
        adds: [],
      },
    }
  }

  const scope = effectScope()
  try {
    const prompt = ref('prompt A')
    const active = ref(true)
    const currentProfileId = ref<string | null>('p1')
    const api = scope.run(() =>
      createPromptSuggestions(
        { prompt, active },
        { currentProfileId, initialProfileId: 'p1', post },
      ),
    )!

    // Start A1 (stays deferred)
    const reqA1 = api.suggestNow()

    // Move to B (completes)
    prompt.value = 'prompt B'
    await api.suggestNow()
    assert.equal(api.answer.value?.text, 'prompt B')

    // Return to A: starts A2 (stays deferred while pending === 'prompt A')
    prompt.value = 'prompt A'
    const reqA2 = api.suggestNow()
    assert.equal(api.pending.value, 'prompt A')

    // A1 resolves LATE with a non-canceled stale payload WHILE A2 is still in flight
    resolveA1({
      data: {
        phrases: [{ from: 0, to: 8, text: 'prompt A', kind: 'scene', way: 'detail', label: 'STALE_A1' }],
        adds: [],
      },
    })
    await reqA1

    // A1 must NOT have cleared A2's pending state or published STALE_A1
    assert.equal(api.pending.value, 'prompt A')
    assert.equal(api.answer.value?.text, 'prompt B')

    // Now A2 resolves with fresh suggestions
    resolveA2({
      data: {
        phrases: [{ from: 0, to: 8, text: 'prompt A', kind: 'scene', way: 'detail', label: 'FRESH_A2' }],
        adds: [],
      },
    })
    await reqA2
    assert.equal(api.pending.value, null)
    assert.equal(api.answer.value?.text, 'prompt A')
    assert.equal(api.answer.value?.suggestions.phrases[0]?.label, 'FRESH_A2')
  } finally {
    scope.stop()
  }
})


