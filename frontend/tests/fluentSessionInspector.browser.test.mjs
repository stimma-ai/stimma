import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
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
    cssCodeSplit: false,
    lib: {
      entry: fileURLToPath(new URL('./fixtures/fluentSessionInspector.ts', import.meta.url)),
      name: 'FluentSessionInspectorTest',
      formats: ['iife'],
    },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const css = output.find(item => item.type === 'asset' && item.fileName.endsWith('.css'))
const SHOTS = process.env.FLUENT_INSPECTOR_SHOTS_DIR

const SAMPLE_TRACE = {
  scope_key: 'tool-tab-42',
  profile_id: 'profile-alpha',
  system_prompt: 'You are Stimma’s Fluent prompt-session assistant for one tool tab.',
  live_session_id: 'chat:24',
  live_chat_id: 24,
  sessions: [
    {
      chat_id: 24,
      session_id: 'chat:24',
      status: 'live',
      created_at: '2026-12-06T14:10:00.000000Z',
      updated_at: '2026-12-06T14:10:15.000000Z',
      touched_at: '2026-12-06T14:10:15.000000Z',
      ended_at: null,
      project_id: 1,
      driver: 'claude',
      model: 'claude-sonnet-4-6',
      parent_count: 2,
      fork_count: 2,
      error_count: 1,
      running_count: 0,
      has_reconstructed_turns: false,
      runtime_sessions: [
        {
          id: 91,
          driver: 'claude',
          model: 'claude-sonnet-4-6',
          vendor_session_id: 'claude-sess-abc123',
          state: 'active',
          created_at: '2026-12-06T14:10:00.100000Z',
          updated_at: '2026-12-06T14:10:15.000000Z',
        },
      ],
      calls: [
        {
          call_id: 'call-10',
          seq: 10,
          chat_id: 24,
          kind: 'parent',
          op: 'slot_read',
          label: 'Read slot #1: young potter',
          status: 'completed',
          turn_index: 1,
          parent_turn_index: null,
          forked: false,
          fork_mode: null,
          fork_reason: null,
          driver: 'claude',
          model: 'claude-sonnet-4-6',
          request_system: 'Read the variable <slot> in context.',
          request_text: 'A <young potter> working in a warm studio',
          system_prompt_override: null,
          image_count: 0,
          response_text: '{"kind":"person","people":true}',
          error: null,
          error_code: null,
          started_at: '2026-12-06T14:10:01.000000Z',
          ended_at: '2026-12-06T14:10:01.420000Z',
          duration_ms: 420,
          source: 'memory+db',
        },
        {
          call_id: 'call-11',
          seq: 11,
          chat_id: 24,
          kind: 'parent',
          op: 'ages_check',
          label: 'Check subject ages',
          status: 'completed',
          turn_index: 2,
          parent_turn_index: null,
          forked: false,
          fork_mode: null,
          fork_reason: null,
          driver: 'claude',
          model: 'claude-sonnet-4-6',
          request_system: 'Classify subject age groups.',
          request_text: 'Prompt: A <young potter> working in a warm studio',
          system_prompt_override: null,
          image_count: 0,
          response_text: '{"ages":["adult"]}',
          error: null,
          error_code: null,
          started_at: '2026-12-06T14:10:02.000000Z',
          ended_at: '2026-12-06T14:10:02.310000Z',
          duration_ms: 310,
          source: 'memory+db',
        },
        {
          call_id: 'call-12',
          seq: 12,
          chat_id: 24,
          kind: 'fork',
          op: 'variant_write',
          label: 'Write variants (first): young potter',
          status: 'completed',
          turn_index: null,
          parent_turn_index: 2,
          forked: true,
          fork_mode: 'native_fork',
          fork_reason: null,
          driver: 'claude',
          model: 'claude-sonnet-4-6',
          vendor_session_id: 'claude-fork-var-001',
          request_system: 'Write 8 slot replacements as JSONL.',
          request_text: 'Slot #1: young potter',
          system_prompt_override: null,
          image_count: 0,
          response_text: '{"v":"ceramicist in a linen apron"}\n{"v":"apprentice shaping stoneware"}',
          error: null,
          error_code: null,
          started_at: '2026-12-06T14:10:03.000000Z',
          ended_at: '2026-12-06T14:10:04.100000Z',
          duration_ms: 1100,
          source: 'memory',
        },
        {
          call_id: 'call-13',
          seq: 13,
          chat_id: 24,
          kind: 'fork',
          op: 'finalize_improve',
          label: 'Improve prompt (fill)',
          status: 'error',
          turn_index: null,
          parent_turn_index: 2,
          forked: false,
          fork_mode: 'seeded_fallback',
          fork_reason: 'parent_busy',
          driver: 'claude',
          model: 'claude-sonnet-4-6',
          vendor_session_id: 'claude-fork-imp-002',
          request_system: 'Expand visual detail for Flux Dev.',
          request_text: 'A ceramicist in a linen apron working in a warm studio',
          system_prompt_override: null,
          image_count: 0,
          response_text: null,
          error: 'Provider rate limit exceeded',
          error_code: 'plan_limit',
          started_at: '2026-12-06T14:10:05.000000Z',
          ended_at: '2026-12-06T14:10:05.800000Z',
          duration_ms: 800,
          source: 'memory',
        },
      ],
    },
    {
      chat_id: 19,
      session_id: 'chat:19',
      status: 'ended',
      created_at: '2026-12-06T13:50:00.000000Z',
      updated_at: '2026-12-06T13:52:00.000000Z',
      touched_at: '2026-12-06T13:52:00.000000Z',
      ended_at: '2026-12-06T13:55:00.000000Z',
      project_id: 1,
      driver: 'pydantic_ai',
      model: 'openrouter/gemini-2.5-flash',
      parent_count: 1,
      fork_count: 1,
      error_count: 0,
      running_count: 0,
      has_reconstructed_turns: false,
      runtime_sessions: [],
      calls: [
        {
          call_id: 'call-1',
          seq: 1,
          chat_id: 19,
          kind: 'parent',
          op: 'input_roles',
          label: 'Input image roles (1 image)',
          status: 'completed',
          turn_index: 1,
          parent_turn_index: null,
          forked: false,
          fork_mode: null,
          fork_reason: null,
          driver: 'pydantic_ai',
          model: 'openrouter/gemini-2.5-flash',
          request_system: 'Classify input image roles.',
          request_text: 'Change the jacket to denim',
          system_prompt_override: null,
          image_count: 1,
          response_text: '{"images":[{"image":1,"role":"change"}]}',
          error: null,
          error_code: null,
          started_at: '2026-12-06T13:50:01.000000Z',
          ended_at: '2026-12-06T13:50:01.350000Z',
          duration_ms: 350,
          source: 'memory+db',
        },
        {
          call_id: 'call-2',
          seq: 2,
          chat_id: 19,
          kind: 'fork',
          op: 'finalize_translate',
          label: 'Translate prompt (Japanese)',
          status: 'completed',
          turn_index: null,
          parent_turn_index: 1,
          forked: true,
          fork_mode: 'prefix_snapshot',
          fork_reason: null,
          driver: 'pydantic_ai',
          model: 'openrouter/gemini-2.5-flash',
          request_system: 'Translate the prompt into Japanese.',
          request_text: 'Change the jacket to denim',
          system_prompt_override: null,
          image_count: 0,
          response_text: 'ジャケットをデニムに変える',
          error: null,
          error_code: null,
          started_at: '2026-12-06T13:50:02.000000Z',
          ended_at: '2026-12-06T13:50:02.600000Z',
          duration_ms: 600,
          source: 'memory',
        },
      ],
    },
  ],
}

async function boot(t, pageOptions = { viewport: { width: 1280, height: 840 } }) {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage(pageOptions)
  const errors = []
  const traceRequests = []
  page.on('pageerror', error => errors.push(error.message))

  await page.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.pathname.endsWith('/prompt-programs/session-trace')) {
      traceRequests.push({
        scopeKey: url.searchParams.get('scope_key'),
        profileHeader: route.request().headers()['x-profile-id'] ?? null,
      })
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(SAMPLE_TRACE),
      })
      return
    }
    if (url.pathname.includes('/api/')) {
      await route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
      return
    }
    await route.fulfill({
      contentType: 'text/html',
      body: '<html data-theme="dark"><head><meta name="viewport" content="width=device-width"></head><body><div id="app"></div></body></html>',
    })
  })

  await page.goto('http://fluent-inspector.test/')
  if (css) await page.addStyleTag({ content: String(css.source) })
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  t.after(() => assert.deepEqual(errors, []))
  return { page, traceRequests }
}

test('bug icon is gated on dev mode, works in Direct mode, and shows sessions + branching forks', async t => {
  const { page, traceRequests } = await boot(t)

  // Dev mode OFF: bug icon is hidden in the Fluent menu
  await page.locator('[data-fluent-chip]').click()
  const menu = page.locator('[data-fluent-menu]')
  await expect(menu).toBeVisible()
  await expect(menu.locator('[data-fluent-session-debug]')).toHaveCount(0)

  // Enable dev mode & switch to Direct (program.status === 'off'): bug icon MUST still appear!
  await page.evaluate(() => {
    window.setDevMode(true)
    window.setWay('direct')
  })
  const bugBtn = menu.locator('[data-fluent-session-debug]')
  await expect(bugBtn).toBeVisible()
  await bugBtn.click()

  // Inspector modal opens and fetches /prompt-programs/session-trace with scope_key and profile header
  const modal = page.locator('[data-fluent-session-inspector]')
  await expect(modal).toBeVisible()
  assert.equal(traceRequests.length, 1)
  assert.deepEqual(traceRequests[0], { scopeKey: 'tool-tab-42', profileHeader: 'profile-alpha' })

  // Sidebar shows both Live (Chat #24) and Ended (Chat #19) sessions
  const rows = modal.locator('[data-session-row]')
  await expect(rows).toHaveCount(2)
  await expect(rows.nth(0)).toContainText('Live')
  await expect(rows.nth(0)).toContainText('Chat #24')
  await expect(rows.nth(0)).toContainText('2 parent')
  await expect(rows.nth(0)).toContainText('2 forks')
  await expect(rows.nth(1)).toContainText('Ended')
  await expect(rows.nth(1)).toContainText('Chat #19')

  // Live session timeline renders sequential parent turns and branching forks off T2
  await expect(modal.locator('[data-trace-call][data-call-kind="parent"]')).toHaveCount(2)
  await expect(modal.locator('[data-trace-call][data-call-kind="fork"]')).toHaveCount(2)
  const forkBranch = modal.locator('[data-fork-branch]')
  await expect(forkBranch).toContainText('2 ephemeral forks off T2')
  await expect(forkBranch).toContainText('Native fork')
  await expect(forkBranch).toContainText('Seeded fallback')

  // Expand a parent turn and a failed fork to inspect request/response and fallback reason
  await modal.locator('[data-call-id="call-10"] > button').click()
  await expect(modal.locator('[data-call-id="call-10"] [data-call-details]')).toContainText('Read the variable <slot> in context.')
  await expect(modal.locator('[data-call-id="call-10"] [data-call-details]')).toContainText('{"kind":"person","people":true}')

  await modal.locator('[data-call-id="call-13"] > button').click()
  const forkDetails = modal.locator('[data-call-id="call-13"] [data-call-details]')
  await expect(forkDetails).toContainText('Parent turn was running; seeded with prior transcript')
  await expect(forkDetails.locator('[data-fork-vendor-session]')).toContainText('claude-fork-imp-002')
  await expect(forkDetails).toContainText('[plan_limit]')
  await expect(forkDetails).toContainText('Provider rate limit exceeded')

  if (SHOTS) {
    await page.screenshot({ path: `${SHOTS}/fluent-session-inspector-live.png` })
  }

  // Filter by Forks: parent turn T2 remains as compact branch context while both forks stay visible
  await modal.locator('[data-trace-filter="fork"]').click()
  await expect(modal.locator('[data-trace-call][data-call-kind="parent"]')).toHaveCount(0)
  await expect(modal.locator('[data-trace-call][data-call-kind="fork"]')).toHaveCount(2)
  await expect(modal.locator('[data-session-timeline]')).toContainText('T2')

  // Filter by Errors: only the failed fork shows
  await modal.locator('[data-trace-filter="error"]').click()
  await expect(modal.locator('[data-trace-call][data-call-kind="fork"]')).toHaveCount(1)
  await expect(modal.locator('[data-call-id="call-13"]')).toBeVisible()

  // Reset filter to All and switch to Ended session (Chat #19)
  await modal.locator('[data-trace-filter="all"]').click()
  await rows.nth(1).click()
  await expect(modal.locator('[data-trace-call][data-call-kind="parent"]')).toHaveCount(1)
  await expect(modal.locator('[data-trace-call][data-call-kind="fork"]')).toHaveCount(1)
  await expect(modal.locator('[data-session-timeline]')).toContainText('Input image roles (1 image)')
  await expect(modal.locator('[data-session-timeline]')).toContainText('Translate prompt (Japanese)')
  await expect(modal.locator('[data-session-timeline]')).toContainText('Prefix snapshot')
})
