import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium } from '@playwright/test'
import config from '../vite.config.js'

const base = config({})
const built = await build({
  ...base,
  configFile: false,
  logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: {
    write: false,
    minify: false,
    lib: {
      entry: fileURLToPath(new URL('./fixtures/fluentSessionEnd.ts', import.meta.url)),
      name: 'FluentSessionEndTest',
      formats: ['iife'],
    },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

test('endSession cancels queued prepares and suppresses further prepares for a closed tab', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', err => errors.push(err.message))

  const nonCachePrepares = []
  const endCalls = []
  let releaseFirstPrepare
  let firstPrepareSeen
  const firstPrepareReady = new Promise(resolve => { firstPrepareSeen = resolve })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/prepare') {
      const body = req.postDataJSON() || {}
      if (!body.cache_only) {
        nonCachePrepares.push(body)
        if (nonCachePrepares.length === 1) {
          firstPrepareSeen()
          await new Promise(resolve => { releaseFirstPrepare = resolve })
        }
        return route.fulfill({
          json: {
            key: 'prog-1',
            slots: [{ id: 's1', n: 0, words: 'cat', label: 'Cat', state: 'ready', choice_id: 'c1' }],
            choices: [{ id: 'c1', kind: 'slot', label: 'Cat' }],
            reading: false,
            working: false,
          },
        })
      }
      return route.fulfill({ json: { key: null } })
    }
    if (path === '/api/prompt-programs/end') {
      endCalls.push(req.postDataJSON() || {})
      return route.fulfill({ json: { ended: true } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  assert.deepEqual(errors, [])

  // 1. Start first prepare (held open until releaseFirstPrepare)
  await page.evaluate(() => {
    window.__p1 = window.fluentSessionTest.program.prepare()
  })
  await firstPrepareReady
  assert.equal(nonCachePrepares.length, 1)

  // 2. Edit prompt while first prepare is in flight and queue a second prepare
  await page.evaluate(() => {
    window.fluentSessionTest.prompt.value = 'a <fox> in the snow'
    window.__p2 = window.fluentSessionTest.program.prepare()
  })

  // 3. Close tab -> endSession() completes while first prepare is still held
  await page.evaluate(async () => {
    await window.fluentSessionTest.program.endSession()
  })
  assert.equal(endCalls.length, 1)
  assert.equal(endCalls[0].scope_key, 'tab-closed-r12')

  // 4. Release first prepare response: queued prepare MUST NOT fire
  releaseFirstPrepare()
  const [r1, r2] = await page.evaluate(async () => [await window.__p1, await window.__p2])
  assert.equal(r1, false)
  assert.equal(r2, false)
  await page.waitForTimeout(100)
  assert.equal(nonCachePrepares.length, 1, 'queued prepare must not fire after endSession')

  // 5. Further prepare / lookup / doneTyping / ensureReady on the closed view send nothing
  const followUp = await page.evaluate(async () => {
    const p = window.fluentSessionTest.program
    const ok = await p.prepare()
    await p.lookup()
    p.doneTyping()
    p.ensureReady()
    return ok
  })
  await page.waitForTimeout(100)
  assert.equal(followUp, false)
  assert.equal(nonCachePrepares.length, 1, 'closed view must not send any further prepare requests')
  assert.deepEqual(errors, [])
})

test('resetSession invalidates old work, completes /end, and resumes Fluent prepares after Remix', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', err => errors.push(err.message))

  const events = []
  let releaseEnd
  let endSeen
  const endReady = new Promise(resolve => { endSeen = resolve })
  let postResetPrepareSeen
  const postResetPrepareReady = new Promise(resolve => { postResetPrepareSeen = resolve })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/prepare') {
      const body = req.postDataJSON() || {}
      if (!body.cache_only) {
        events.push(`prepare:${body.prompt}`)
        if (body.prompt === 'a <hawk> over mountains') {
          postResetPrepareSeen()
          return route.fulfill({
            json: {
              key: 'prog-2',
              slots: [{ id: 's2', n: 0, words: 'hawk', label: 'Hawk', state: 'ready', choice_id: 'c2' }],
              choices: [{ id: 'c2', kind: 'slot', label: 'Hawk' }],
              reading: false,
              working: false,
            },
          })
        }
        return route.fulfill({
          json: {
            key: 'prog-1',
            slots: [{ id: 's1', n: 0, words: 'cat', label: 'Cat', state: 'ready', choice_id: 'c1' }],
            choices: [{ id: 'c1', kind: 'slot', label: 'Cat' }],
            reading: false,
            working: false,
          },
        })
      }
      return route.fulfill({ json: { key: null } })
    }
    if (path === '/api/prompt-programs/end') {
      events.push('end:start')
      endSeen()
      await new Promise(resolve => { releaseEnd = resolve })
      events.push('end:done')
      return route.fulfill({ json: { ended: true } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  assert.deepEqual(errors, [])

  // 1. Prepare works before Remix
  const before = await page.evaluate(async () => {
    const ok = await window.fluentSessionTest.program.prepare()
    return {
      ok,
      key: window.fluentSessionTest.program.program.value?.key ?? null,
      status: window.fluentSessionTest.program.status.value,
    }
  })
  assert.deepEqual(before, { ok: true, key: 'prog-1', status: 'ready' })

  // 2. Remix: call resetSession(), replace prompt immediately, and request prepare while /end is in flight
  await page.evaluate(() => {
    window.__resetDone = window.fluentSessionTest.program.resetSession()
    window.fluentSessionTest.prompt.value = 'a <hawk> over mountains'
    window.__afterResetPrepare = window.fluentSessionTest.program.prepare()
  })
  await endReady
  await page.waitForTimeout(50)
  // The remixed prepare must wait for /end rather than racing ahead of it
  assert.equal(events.includes('prepare:a <hawk> over mountains'), false)

  // 3. Release /end: the remixed prepare proceeds and lands cleanly in the same tab
  releaseEnd()
  await postResetPrepareReady
  const after = await page.evaluate(async () => {
    await window.__resetDone
    const ok = await window.__afterResetPrepare
    return {
      ok,
      key: window.fluentSessionTest.program.program.value?.key ?? null,
      status: window.fluentSessionTest.program.status.value,
    }
  })
  assert.deepEqual(after, { ok: true, key: 'prog-2', status: 'ready' })
  assert.ok(events.indexOf('end:done') < events.indexOf('prepare:a <hawk> over mountains'))
  assert.deepEqual(errors, [])
})

test('tab close cancels debounced element resolution so /api/elements/resolve cannot reopen a closed session', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', err => errors.push(err.message))

  const resolvePrompts = []
  const endCalls = []

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/elements/resolve') {
      const body = req.postDataJSON() || {}
      resolvePrompts.push(body.prompt)
      return route.fulfill({
        json: {
          mode: 'deterministic',
          key: `plan-${resolvePrompts.length}`,
          selected_refs: [],
          selected_loras: [],
          resolved_guidance: '',
          warnings: [],
          elements: [],
        },
      })
    }
    if (path === '/api/prompt-programs/end') {
      endCalls.push(req.postDataJSON() || {})
      return route.fulfill({ json: { ended: true } })
    }
    if (path === '/api/prompt-programs/prepare') {
      return route.fulfill({ json: { key: null } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.waitForTimeout(80)
  const initialCount = resolvePrompts.length
  assert.ok(initialCount >= 1, 'initial element resolve should run on mount')

  // Edit prompt to schedule a debounced /api/elements/resolve, then close the tab before debounce fires
  await page.evaluate(async () => {
    window.fluentSessionTest.globalPrefs.value.prompt = 'Milo standing by a lighthouse at dusk'
    await Promise.resolve()
    await Promise.resolve()
    window.fluentSessionTest.elements.closeSession()
    await window.fluentSessionTest.program.endSession()
  })
  // Even explicitly calling resolveNow / ensureResolved after closeSession must send nothing
  await page.evaluate(async () => {
    await window.fluentSessionTest.elements.resolveNow()
    await window.fluentSessionTest.elements.ensureResolved()
  })
  await page.waitForTimeout(150)

  assert.equal(endCalls.length, 1)
  assert.equal(resolvePrompts.length, initialCount, 'no element resolve may fire after tab close')
  assert.deepEqual(errors, [])
})

test('Remix holds element resolution until Fluent /end completes so no mid-teardown fallback plan is cached', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', err => errors.push(err.message))

  const events = []
  let endActive = false
  let releaseEnd
  let endSeen
  const endReady = new Promise(resolve => { endSeen = resolve })
  let postRemixResolveSeen
  const postRemixResolveReady = new Promise(resolve => { postRemixResolveSeen = resolve })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/end') {
      endActive = true
      events.push('end:start')
      endSeen()
      await new Promise(resolve => { releaseEnd = resolve })
      endActive = false
      events.push('end:done')
      return route.fulfill({ json: { ended: true } })
    }
    if (path === '/api/elements/resolve') {
      const body = req.postDataJSON() || {}
      events.push(`resolve:${body.prompt}:${endActive ? 'during-end' : 'after-end'}`)
      if (body.prompt === 'remixed portrait of Milo') {
        postRemixResolveSeen()
      }
      return route.fulfill({
        json: {
          mode: endActive ? 'fallback' : 'resolved',
          key: `plan-${events.length}`,
          selected_refs: [],
          selected_loras: [],
          resolved_guidance: endActive ? '' : 'Keep Milo facing left.',
          warnings: endActive ? ['fallback during teardown'] : [],
          elements: [],
        },
      })
    }
    if (path === '/api/prompt-programs/prepare') {
      return route.fulfill({ json: { key: null } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.waitForTimeout(80)

  // Mirror loadRemix + startAgentConversationOver: hold element resolution across both
  // restore AND resetSession(), release the remix hold immediately, and even kick ensureResolved().
  await page.evaluate(() => {
    const { globalPrefs, prompt, program, elements } = window.fluentSessionTest
    const remixHold = elements.holdForHandoff()
    const resetHold = elements.holdForHandoff()
    const resetDone = program.resetSession()
    void resetDone.finally(() => { elements.endRestore(resetHold) })
    elements.beginRestore()
    prompt.value = 'remixed portrait of Milo'
    globalPrefs.value.prompt = 'remixed portrait of Milo'
    elements.restoreLineage([
      { asset_id: 42, revision_id: 1, name: 'Milo', kind: 'character', refs: [], unchecked: [] },
    ])
    elements.endRestore(remixHold)
    window.__remixResetDone = resetDone
    window.__remixEnsureDone = elements.ensureResolved()
  })

  await endReady
  await page.waitForTimeout(80)
  // No /api/elements/resolve for the remixed prompt may fire while /end is in flight
  assert.equal(
    events.some(e => e.startsWith('resolve:remixed portrait of Milo:')),
    false,
    `element resolve must wait for /end to finish; events=${JSON.stringify(events)}`,
  )

  // Release /end: resolution runs once afterward and caches the real resolved plan (never fallback)
  releaseEnd()
  await postRemixResolveReady
  const plan = await page.evaluate(async () => {
    await window.__remixResetDone
    return await window.__remixEnsureDone
  })
  assert.equal(plan?.mode, 'resolved')
  assert.equal(plan?.resolved_guidance, 'Keep Milo facing left.')
  assert.ok(events.includes('resolve:remixed portrait of Milo:after-end'))
  assert.equal(events.includes('resolve:remixed portrait of Milo:during-end'), false)
  assert.ok(events.indexOf('end:done') < events.indexOf('resolve:remixed portrait of Milo:after-end'))
  // Waiting Run (ensureResolved) and the scheduled endRestore callback must share ONE resolve
  await page.waitForTimeout(80)
  assert.equal(
    events.filter(e => e === 'resolve:remixed portrait of Milo:after-end').length,
    1,
    `expected exactly one post-reset resolve; events=${JSON.stringify(events)}`,
  )
  assert.deepEqual(errors, [])
})

test('R15-2: Remix Use Prompt with identical inputs invalidates the pre-reset plan and resolves once after /end', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  let endActive = false
  let releaseEnd
  let endReadyResolve
  const endReady = new Promise(resolve => { endReadyResolve = resolve })
  let resolveCount = 0
  const events = []

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/end') {
      endActive = true
      events.push('end:start')
      endReadyResolve()
      await new Promise(resolve => { releaseEnd = resolve })
      endActive = false
      events.push('end:done')
      return route.fulfill({ json: { ended: true } })
    }
    if (path === '/api/elements/resolve') {
      resolveCount += 1
      const phase = endActive ? 'during-end' : (events.includes('end:done') ? 'after-end' : 'before-end')
      events.push(`resolve#${resolveCount}:${phase}`)
      return route.fulfill({
        json: {
          mode: 'resolved',
          key: `plan-${phase}-${resolveCount}`,
          selected_refs: [],
          selected_loras: [],
          resolved_guidance: phase === 'after-end' ? 'Post-reset guidance' : 'Pre-reset guidance',
          warnings: [],
          elements: [],
        },
      })
    }
    if (path === '/api/prompt-programs/prepare') {
      return route.fulfill({ json: { key: null } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.waitForTimeout(80)

  // First establish a cached pre-reset plan for identical inputs
  const beforePlan = await page.evaluate(async () => {
    const { globalPrefs, prompt, elements } = window.fluentSessionTest
    prompt.value = 'portrait of Milo'
    globalPrefs.value.prompt = 'portrait of Milo'
    elements.restoreLineage([
      { asset_id: 42, revision_id: 1, name: 'Milo', kind: 'character', refs: [], unchecked: [] },
    ])
    return await elements.ensureResolved()
  })
  assert.equal(beforePlan?.resolved_guidance, 'Pre-reset guidance')
  await page.waitForTimeout(60)
  const resolvesBefore = resolveCount

  // Mirror handleRemixUsePrompt with IDENTICAL prompt/inputs: holdForHandoff + resetSession,
  // and immediately hit Run (ensureResolved) while /end is in flight.
  await page.evaluate(() => {
    const { program, elements } = window.fluentSessionTest
    const resetHold = elements.holdForHandoff()
    const resetDone = program.resetSession()
    void resetDone.finally(() => { elements.endRestore(resetHold) })
    window.__r15ResetDone = resetDone
    window.__r15EnsureDone = elements.ensureResolved()
  })

  await endReady
  await page.waitForTimeout(60)
  assert.equal(resolveCount, resolvesBefore, `no resolve may fire during /end; events=${JSON.stringify(events)}`)

  releaseEnd()
  const afterPlan = await page.evaluate(async () => {
    await window.__r15ResetDone
    return await window.__r15EnsureDone
  })
  await page.waitForTimeout(80)

  assert.equal(afterPlan?.resolved_guidance, 'Post-reset guidance')
  assert.equal(
    events.filter(e => e.endsWith(':after-end')).length,
    1,
    `expected exactly one post-reset resolve for identical inputs; events=${JSON.stringify(events)}`,
  )
  assert.deepEqual(errors, [])
})

test('R16-2: reverting Enhance while an element resolve is in flight invalidates the stale response', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  let releasePlanB
  let planBSeen
  const planBReady = new Promise(resolve => { planBSeen = resolve })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/elements/resolve') {
      const body = req.postDataJSON() || {}
      if (body.enhance_enabled) {
        planBSeen()
        await new Promise(resolve => { releasePlanB = resolve })
        return route.fulfill({
          json: {
            mode: 'resolved',
            key: 'plan-B',
            selected_refs: [],
            selected_loras: [],
            resolved_guidance: 'STALE PLAN B',
            warnings: [],
            elements: [],
          },
        })
      }
      return route.fulfill({
        json: {
          mode: 'resolved',
          key: 'plan-A',
          selected_refs: [],
          selected_loras: [],
          resolved_guidance: 'PLAN A',
          warnings: [],
          elements: [],
        },
      })
    }
    if (path === '/api/prompt-programs/prepare') {
      return route.fulfill({ json: { key: null } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.waitForTimeout(80)

  // Ensure initial plan A (enhance_enabled=false) is cached
  const initialGuidance = await page.evaluate(async () => {
    const { elements } = window.fluentSessionTest
    const p = await elements.ensureResolved()
    return p?.resolved_guidance
  })
  assert.equal(initialGuidance, 'PLAN A')

  // Enable Enhance -> starts request B (held open)
  await page.evaluate(() => {
    const { globalPrefs } = window.fluentSessionTest
    globalPrefs.value = {
      ...globalPrefs.value,
      promptOptions: { autoImprove: { enabled: true } },
    }
  })
  await planBReady

  // Revert Enhance back to false BEFORE B returns
  await page.evaluate(() => {
    const { globalPrefs } = window.fluentSessionTest
    globalPrefs.value = {
      ...globalPrefs.value,
      promptOptions: { autoImprove: { enabled: false } },
    }
  })
  await page.waitForTimeout(40)

  // Now release late response B -> must be invalidated and never overwrite plan A
  releasePlanB()
  await page.waitForTimeout(80)

  const currentGuidance = await page.evaluate(() => {
    return window.fluentSessionTest.elements.plan.value?.resolved_guidance
  })
  assert.equal(currentGuidance, 'PLAN A')
  assert.deepEqual(errors, [])
})

test('R16-3: suggestions and kindOf wait for Remix /end past debounce and invalidate pre-reset caches', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  let endActive = false
  let releaseEnd
  let endSeen
  const endReady = new Promise(resolve => { endSeen = resolve })
  const events = []

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/end') {
      endActive = true
      events.push('end:start')
      endSeen()
      await new Promise(resolve => { releaseEnd = resolve })
      endActive = false
      events.push('end:done')
      return route.fulfill({ json: { ended: true } })
    }
    if (path === '/api/prompt-programs/suggest') {
      const body = req.postDataJSON() || {}
      const phase = endActive ? 'during-end' : (events.includes('end:done') ? 'after-end' : 'before-end')
      events.push(`suggest:${body.prompt}:${phase}`)
      return route.fulfill({
        json: {
          phrases: [],
          adds: phase === 'after-end'
            ? [{ key: 'light', label: 'the light', at: 0, text: '<light>' }]
            : [{ key: 'camera', label: 'the camera', at: 0, text: '<camera>' }],
        },
      })
    }
    if (path === '/api/prompt-programs/suggest-kind') {
      const phase = endActive ? 'during-end' : (events.includes('end:done') ? 'after-end' : 'before-end')
      events.push(`kind:${phase}`)
      return route.fulfill({ json: { kind: phase === 'after-end' ? 'new-kind' : 'old-kind' } })
    }
    if (path === '/api/prompt-programs/prepare') {
      return route.fulfill({ json: { key: null } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await page.waitForTimeout(80)

  // Seed pre-reset cache for both /suggest and /suggest-kind
  const preKind = await page.evaluate(async () => {
    const { suggestions, prompt } = window.fluentSessionTest
    await suggestions.suggestNow()
    return await suggestions.kindOf(prompt.value, 2, 7)
  })
  assert.equal(preKind, 'old-kind')

  // Start Remix teardown and change prompt; hold /end open past the 900ms suggest debounce
  const duringKind = await page.evaluate(async () => {
    const { program, prompt, suggestions } = window.fluentSessionTest
    window.__r16ResetDone = program.resetSession()
    prompt.value = 'remixed prompt text'
    return await suggestions.kindOf('remixed prompt text', 0, 7)
  })
  assert.equal(duringKind, null)

  await endReady
  await page.waitForTimeout(1050)
  assert.equal(
    events.some(e => e.endsWith(':during-end')),
    false,
    `no /suggest or /suggest-kind may fire during /end; events=${JSON.stringify(events)}`,
  )

  // Release /end: suggestions resume after teardown and kindOf fetches fresh post-reset kind
  releaseEnd()
  await page.evaluate(async () => { await window.__r16ResetDone })
  const postResult = await page.evaluate(async () => {
    const { suggestions, prompt } = window.fluentSessionTest
    await suggestions.suggestNow()
    const kind = await suggestions.kindOf(prompt.value, 0, 7)
    return {
      adds: suggestions.answer.value?.suggestions?.adds?.map(a => a.key) || [],
      kind,
    }
  })
  assert.deepEqual(postResult.adds, ['light'])
  assert.equal(postResult.kind, 'new-kind')
  assert.ok(events.indexOf('end:done') < events.indexOf('suggest:remixed prompt text:after-end'))
  assert.ok(events.indexOf('end:done') < events.indexOf('kind:after-end'))
  assert.deepEqual(errors, [])
})

test('R20-2: delayed endSession after profile switch sends /end to the owning profile, not the newly active profile', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())

  // Case A: tab mounted under named profile 'profile-a', switches to 'profile-b' while waiting on pending reset
  {
    const page = await browser.newPage()
    const errors = []
    page.on('pageerror', e => errors.push(String(e)))

    const endHeaders = []
    let releaseFirstEnd
    let firstEndSeen
    const firstEndReady = new Promise(resolve => { firstEndSeen = resolve })

    await page.addInitScript(() => {
      localStorage.setItem('profileId', 'profile-a')
    })

    await page.route('**/*', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      if (path === '/') {
        return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
      }
      if (path === '/api/prompt-programs/end') {
        endHeaders.push(req.headers()['x-profile-id'] ?? null)
        if (endHeaders.length === 1) {
          firstEndSeen()
          await new Promise(resolve => { releaseFirstEnd = resolve })
        }
        return route.fulfill({ json: { ended: true } })
      }
      return route.fulfill({ json: {} })
    })

    await page.goto('http://fluent-session-end.test/')
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
    assert.deepEqual(errors, [])

    await page.evaluate(() => {
      window.__r20Reset = window.fluentSessionTest.program.resetSession()
    })
    await firstEndReady

    // Close the tab (waits on pendingReset), then switch active profile to profile-b before reset completes
    await page.evaluate(() => {
      window.__r20End = window.fluentSessionTest.program.endSession()
      window.fluentSessionTest.setCurrentProfileId('profile-b', { report: false })
    })

    releaseFirstEnd()
    await page.evaluate(async () => {
      await window.__r20Reset
      await window.__r20End
    })

    assert.deepEqual(endHeaders, ['profile-a', 'profile-a'])
    assert.deepEqual(errors, [])
    await page.close()
  }

  // Case B: tab mounted under 'default' profile, switches to 'profile-b' while waiting on pending reset
  {
    const page = await browser.newPage()
    const errors = []
    page.on('pageerror', e => errors.push(String(e)))

    const endHeaders = []
    let releaseFirstEnd
    let firstEndSeen
    const firstEndReady = new Promise(resolve => { firstEndSeen = resolve })

    await page.addInitScript(() => {
      localStorage.setItem('profileId', 'default')
    })

    await page.route('**/*', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      if (path === '/') {
        return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
      }
      if (path === '/api/prompt-programs/end') {
        endHeaders.push(req.headers()['x-profile-id'] ?? null)
        if (endHeaders.length === 1) {
          firstEndSeen()
          await new Promise(resolve => { releaseFirstEnd = resolve })
        }
        return route.fulfill({ json: { ended: true } })
      }
      return route.fulfill({ json: {} })
    })

    await page.goto('http://fluent-session-end.test/')
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
    assert.deepEqual(errors, [])

    await page.evaluate(() => {
      window.__r20Reset = window.fluentSessionTest.program.resetSession()
    })
    await firstEndReady

    await page.evaluate(() => {
      window.__r20End = window.fluentSessionTest.program.endSession()
      window.fluentSessionTest.setCurrentProfileId('profile-b', { report: false })
    })

    releaseFirstEnd()
    await page.evaluate(async () => {
      await window.__r20Reset
      await window.__r20End
    })

    assert.deepEqual(endHeaders, ['default', 'default'])
    assert.deepEqual(errors, [])
    await page.close()
  }
})

test('R21-1: pending Remix reset never sends profile A prompt to profile B after profile switch', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  const leakedToB = []
  const endHeaders = []
  let releaseEnd
  let endSeen
  const endReady = new Promise(resolve => { endSeen = resolve })

  await page.addInitScript(() => {
    localStorage.setItem('profileId', 'profile-a')
  })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const profileHeader = req.headers()['x-profile-id'] ?? null
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (path === '/api/prompt-programs/end') {
      endHeaders.push(profileHeader)
      endSeen()
      await new Promise(resolve => { releaseEnd = resolve })
      return route.fulfill({ json: { ended: true } })
    }
    if (
      path === '/api/prompt-programs/prepare'
      || path === '/api/prompt-programs/suggest'
      || path === '/api/prompt-programs/suggest-kind'
      || path === '/api/elements/resolve'
    ) {
      if (profileHeader === 'profile-b') {
        leakedToB.push({ path, body: req.postDataJSON() || {} })
      }
      return route.fulfill({ json: { key: null, phrases: [], adds: [], mode: 'deterministic', selected_refs: [], selected_loras: [], resolved_guidance: '', warnings: [], elements: [] } })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  assert.deepEqual(errors, [])

  // Start Remix reset under profile-a with a private prompt; hold /end open
  await page.evaluate(() => {
    window.fluentSessionTest.prompt.value = 'private profile-a <secret>'
    window.fluentSessionTest.globalPrefs.value.prompt = 'private profile-a <secret>'
    window.__r21Reset = window.fluentSessionTest.program.resetSession()
  })
  await endReady

  // Switch active profile to profile-b BEFORE the old view unmounts, then release /end
  await page.evaluate(() => {
    window.fluentSessionTest.setCurrentProfileId('profile-b', { report: false })
  })
  releaseEnd()
  await page.evaluate(async () => {
    await window.__r21Reset
    await window.fluentSessionTest.program.lookup()
    await window.fluentSessionTest.program.prepare()
    await window.fluentSessionTest.suggestions.suggestNow()
    await window.fluentSessionTest.suggestions.kindOf('private profile-a <secret>', 0, 7)
    await window.fluentSessionTest.elements.resolveNow()
  })

  // Wait past suggest/element debounce windows to prove nothing resumes under profile-b
  await page.waitForTimeout(1050)
  assert.deepEqual(endHeaders, ['profile-a'])
  assert.deepEqual(leakedToB, [], `no profile-a requests may be sent to profile-b; got ${JSON.stringify(leakedToB)}`)
  assert.deepEqual(errors, [])
})

test('R22-1: same-task profile switch cannot retarget queued Prepare, Suggest, Suggest Kind, or Resolve requests', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))

  const seen = []

  await page.addInitScript(() => {
    localStorage.setItem('profileId', 'profile-a')
  })

  await page.route('**/*', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const profileHeader = req.headers()['x-profile-id'] ?? null
    if (path === '/') {
      return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    }
    if (
      path === '/api/prompt-programs/prepare'
      || path === '/api/prompt-programs/suggest'
      || path === '/api/prompt-programs/suggest-kind'
      || path === '/api/elements/resolve'
    ) {
      seen.push({ path, profileHeader, body: req.postDataJSON() || {} })
      if (path === '/api/prompt-programs/suggest-kind') {
        return route.fulfill({ json: { kind: 'subject' } })
      }
      return route.fulfill({
        json: {
          key: 'k-r22-1',
          slots: [],
          phrases: [],
          adds: [],
          mode: 'deterministic',
          selected_refs: [],
          selected_loras: [],
          resolved_guidance: '',
          warnings: [],
          elements: [],
        },
      })
    }
    return route.fulfill({ json: {} })
  })

  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  assert.deepEqual(errors, [])

  // Queue all four requests under profile-a and switch to profile-b synchronously
  // in the SAME browser task (before Axios's async request interceptor runs).
  await page.evaluate(async () => {
    const t = window.fluentSessionTest
    t.prompt.value = 'private profile-a <secret>'
    t.globalPrefs.value.prompt = 'private profile-a <secret>'
    const p1 = t.program.prepare()
    const p2 = t.suggestions.suggestNow()
    const p3 = t.suggestions.kindOf('private profile-a <secret>', 0, 7)
    const p4 = t.elements.resolveNow()
    t.setCurrentProfileId('profile-b', { report: false })
    await Promise.allSettled([p1, p2, p3, p4])
  })

  const paths = new Set(seen.map(s => s.path))
  assert.ok(paths.has('/api/prompt-programs/prepare'), `expected /prepare in ${JSON.stringify(seen)}`)
  assert.ok(paths.has('/api/prompt-programs/suggest'), `expected /suggest in ${JSON.stringify(seen)}`)
  assert.ok(paths.has('/api/prompt-programs/suggest-kind'), `expected /suggest-kind in ${JSON.stringify(seen)}`)
  assert.ok(paths.has('/api/elements/resolve'), `expected /api/elements/resolve in ${JSON.stringify(seen)}`)
  const leaked = seen.filter(s => s.profileHeader !== 'profile-a')
  assert.deepEqual(leaked, [], `every queued request must stay pinned to profile-a; got ${JSON.stringify(leaked)}`)
  assert.deepEqual(errors, [])
})

test('detaching an Element invalidates both writers immediately and failed resolution retries on Run', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  let offline = false
  let calls = 0
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (path !== '/api/elements/resolve') return route.fulfill({ json: {} })
    calls++
    if (offline === true) return route.fulfill({ status: 503, json: {} })
    const elements = route.request().postDataJSON().elements.map(({ asset_id }) => ({
      asset_id, name: String(asset_id), instructions: { fluent: String(asset_id), enhance: String(asset_id) },
    }))
    const fallback = offline === 'fallback'
    return route.fulfill({ json: { elements, selected_refs: [], selected_loras: [],
      mode: fallback ? 'fallback' : 'resolved', warnings: fallback ? ['Using main images'] : [],
      resolved_guidance: elements.map(e => e.name).join(' ') } })
  })
  await page.goto('http://fluent-session-end.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  assert.equal(await page.evaluate(async () => {
    const { globalPrefs, elements } = window.fluentSessionTest
    globalPrefs.value.elements.attached.push({ asset_id: 43, name: '43' })
    await elements.ensureResolved()
    return elements.elementContext().guidance
  }), '42 43')
  offline = true
  assert.deepEqual(await page.evaluate(async () => {
    const { elements } = window.fluentSessionTest
    elements.detach(42)
    const immediate = elements.fluentContext()
    await elements.ensureResolved()
    return [immediate, elements.elementContext(), elements.agentState().guidance]
  }), [null, null, ''])
  offline = 'fallback'
  const failedCalls = calls
  assert.deepEqual(await page.evaluate(async () => {
    const { elements, toasts } = window.fluentSessionTest
    const plan = await elements.ensureResolved()
    return [plan.mode, elements.elementContext().guidance, toasts.value.filter(t => t.type === 'warning').map(t => t.message)]
  }), ['fallback', '43', ['Couldn’t refresh Elements. Running without their prompt instructions.', 'Using main images']])
  assert.equal(calls, failedCalls + 1)
  offline = false
  assert.deepEqual(await page.evaluate(async () => {
    const { elements } = window.fluentSessionTest
    await elements.ensureResolved()
    await elements.ensureResolved()
    return [elements.elementContext().guidance, elements.fluentContext().elements.map(e => e.name)]
  }), ['43', ['43']])
  assert.equal(calls, failedCalls + 2)
})
