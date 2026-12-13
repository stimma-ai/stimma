#!/usr/bin/env node
/**
 * Release bake verdict aggregator & HTML/Markdown report builder.
 *
 * Reads per-platform results.json files, classifies failures against
 * bake/known-issues.json, and emits:
 *   - verdict.json   (status: 'safe' | 'known_only' | 'blocked')
 *   - report.html    (self-contained human-readable summary)
 *   - summary.md     (GitHub Step Summary markdown)
 */

import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
export const DEFAULT_KNOWN_ISSUES_PATH = path.resolve(__dirname, '..', 'known-issues.json')

/**
 * Validate known-issues.json entries strictly so typos never silently waive real bugs.
 */
export function loadKnownIssues(filePath = DEFAULT_KNOWN_ISSUES_PATH) {
  if (!fs.existsSync(filePath)) return []
  const raw = JSON.parse(fs.readFileSync(filePath, 'utf8'))
  if (!Array.isArray(raw)) {
    throw new Error('known-issues.json must be a JSON array')
  }
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') {
      throw new Error('Every known-issues entry must be an object')
    }
    if (!entry.id || typeof entry.id !== 'string') {
      throw new Error('Known issue entry missing string `id`')
    }
    if (!entry.issue || typeof entry.issue !== 'string') {
      throw new Error(`Known issue ${entry.id} missing string \`issue\``)
    }
    if (!Array.isArray(entry.platforms) || entry.platforms.length === 0) {
      throw new Error(`Known issue ${entry.id} must scope non-empty \`platforms\``)
    }
    if (!entry.stage || typeof entry.stage !== 'string') {
      throw new Error(`Known issue ${entry.id} missing string \`stage\``)
    }
    if (!entry.match || typeof entry.match !== 'string') {
      throw new Error(`Known issue ${entry.id} missing string \`match\``)
    }
  }
  return raw
}

export function matchKnownIssue(failure, knownIssues) {
  const haystack = `${failure.name || ''}\n${failure.detail || ''}`
  for (const entry of knownIssues) {
    if (!entry.platforms.includes(failure.platform) && !entry.platforms.includes('*')) continue
    if (entry.stage !== failure.stage && entry.stage !== '*') continue
    if (haystack.includes(entry.match)) return entry
  }
  return null
}

export const DEFAULT_REQUIRED_STAGES = {
  feed: ['feed'],
  'linux-x64': ['install', 'migrate', 'channels', 'smoke', 'update'],
  'linux-arm64': ['install', 'migrate', 'channels', 'smoke', 'update'],
  'windows-x64': ['install', 'migrate', 'channels', 'smoke', 'update'],
  'macos-arm64': ['install', 'migrate', 'channels', 'smoke', 'update'],
  'headless-amd64': ['install', 'migrate', 'update', 'update-error'],
  'headless-arm64': ['install', 'migrate', 'update', 'update-error'],
}

/**
 * Compute the combined 3-state release verdict across all expected platforms.
 *
 * @param {object} options
 * @param {Array<object>} options.reports - Per-platform report objects
 * @param {Array<string>} options.expectedPlatforms - Platforms required for a safe verdict
 * @param {Array<object>} [options.knownIssues] - Loaded known-issues entries
 * @param {boolean} [options.requireFullStages] - Require evidence for every mandatory stage per platform
 * @param {string} [options.channel]
 * @param {string} [options.version]
 * @param {string} [options.commit]
 */
export function evaluateVerdict({
  reports,
  expectedPlatforms,
  knownIssues = [],
  requireFullStages = false,
  channel = '',
  version = '',
  commit = '',
}) {
  const byPlatform = new Map()
  for (const report of reports) {
    if (report?.platform) byPlatform.set(report.platform, report)
  }

  const missingPlatforms = expectedPlatforms.filter((p) => !byPlatform.has(p))
  const emptyPlatforms = []
  const newFailures = []
  const knownFailures = []
  const warnings = []
  const skips = []
  const platforms = []

  const allPlatformNames = [...new Set([...expectedPlatforms, ...byPlatform.keys()])]
  for (const platform of allPlatformNames) {
    const report = byPlatform.get(platform)
    if (!report) {
      platforms.push({
        platform,
        status: 'missing',
        passed: 0,
        failed: 0,
        known: 0,
        warned: 0,
        skipped: 0,
        durationMs: 0,
      })
      continue
    }

    const checks = Array.isArray(report.checks) ? report.checks : []
    let passed = 0
    let failedNew = 0
    let failedKnown = 0
    let warned = 0
    let skipped = 0
    const satisfiedStages = new Set()

    for (const check of checks) {
      if (check.status === 'pass') {
        passed += 1
        if (check.stage) satisfiedStages.add(check.stage)
      } else if (check.status === 'warn') {
        warned += 1
        warnings.push({ platform, ...check })
      } else if (check.status === 'skip') {
        skipped += 1
        skips.push({ platform, ...check })
        const skipFailure = {
          platform,
          ...check,
          detail: check.detail ? `skipped: ${check.detail}` : 'mandatory check skipped',
        }
        const matched = matchKnownIssue(skipFailure, knownIssues)
        if (matched) {
          failedKnown += 1
          knownFailures.push({ ...skipFailure, knownIssue: matched })
          if (check.stage) satisfiedStages.add(check.stage)
        } else {
          failedNew += 1
          newFailures.push(skipFailure)
        }
      } else if (check.status === 'fail') {
        const failure = { platform, ...check }
        const matched = matchKnownIssue(failure, knownIssues)
        if (matched) {
          failedKnown += 1
          knownFailures.push({ ...failure, knownIssue: matched })
          if (check.stage) satisfiedStages.add(check.stage)
        } else {
          failedNew += 1
          newFailures.push(failure)
        }
      }
    }

    if (requireFullStages && DEFAULT_REQUIRED_STAGES[platform]) {
      for (const reqStage of DEFAULT_REQUIRED_STAGES[platform]) {
        if (!satisfiedStages.has(reqStage)) {
          const missingStageFailure = {
            platform,
            stage: reqStage,
            name: `mandatory stage '${reqStage}' produced no passing or waived evidence`,
            status: 'fail',
            detail: `required stages: ${DEFAULT_REQUIRED_STAGES[platform].join(', ')}`,
          }
          failedNew += 1
          newFailures.push(missingStageFailure)
        }
      }
    }

    if (passed === 0) emptyPlatforms.push(platform)
    const status =
      passed === 0 || failedNew > 0
        ? 'blocked'
        : failedKnown > 0
          ? 'known_only'
          : 'safe'

    platforms.push({
      platform,
      status,
      passed,
      failed: failedNew,
      known: failedKnown,
      warned,
      skipped,
      durationMs: Number(report.durationMs || 0),
    })
  }

  let verdict = 'safe'
  if (missingPlatforms.length > 0 || emptyPlatforms.length > 0 || newFailures.length > 0) {
    verdict = 'blocked'
  } else if (knownFailures.length > 0) {
    verdict = 'known_only'
  }

  return {
    schema: 1,
    verdict,
    generatedAt: new Date().toISOString(),
    channel,
    version,
    commit,
    expectedPlatforms,
    missingPlatforms,
    emptyPlatforms,
    platforms,
    newFailures,
    knownFailures,
    warnings,
    skips,
  }
}

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
}

export function renderMarkdownSummary(result) {
  const badge =
    result.verdict === 'safe'
      ? 'SAFE TO RELEASE'
      : result.verdict === 'known_only'
        ? `KNOWN BUGS ONLY (${result.knownFailures.length})`
        : `BLOCKED (${result.newFailures.length} new failure(s), ${result.missingPlatforms.length} missing)`
  const lines = [
    `## Release Bake Verdict: **${badge}**`,
    '',
    `- **Channel:** \`${result.channel || 'unknown'}\``,
    `- **Version:** \`${result.version || 'unknown'}\``,
    ...(result.commit ? [`- **Commit:** \`${result.commit}\``] : []),
    '',
    '| Platform | Verdict | Pass | New Fail | Known | Warn | Skip | Duration |',
    '|---|---:|---:|---:|---:|---:|---:|---:|',
  ]
  for (const row of result.platforms) {
    const secs = row.durationMs ? `${(row.durationMs / 1000).toFixed(1)}s` : '-'
    lines.push(
      `| \`${row.platform}\` | **${row.status}** | ${row.passed} | ${row.failed} | ${row.known} | ${row.warned} | ${row.skipped} | ${secs} |`,
    )
  }

  if (result.missingPlatforms.length > 0) {
    lines.push('', '### Missing Platforms', ...result.missingPlatforms.map((p) => `- \`${p}\``))
  }
  if (result.newFailures.length > 0) {
    lines.push(
      '',
      '### Blocking Failures',
      ...result.newFailures.map(
        (f) => `- **${f.platform}** \`${f.stage}\` — ${f.name}: ${f.detail || '(no detail)'}`,
      ),
    )
  }
  if (result.knownFailures.length > 0) {
    lines.push(
      '',
      '### Known Issues',
      ...result.knownFailures.map(
        (f) =>
          `- **${f.platform}** \`${f.stage}\` — ${f.name} (${f.knownIssue.issue}: ${f.knownIssue.note || f.knownIssue.id})`,
      ),
    )
  }
  if (result.warnings.length > 0) {
    lines.push(
      '',
      '### Warnings',
      ...result.warnings.map(
        (w) => `- **${w.platform}** \`${w.stage}\` — ${w.name}: ${w.detail || ''}`,
      ),
    )
  }
  return `${lines.join('\n')}\n`
}

export function renderHtmlReport(result) {
  const color =
    result.verdict === 'safe' ? '#0d9488' : result.verdict === 'known_only' ? '#d97706' : '#dc2626'
  const rows = result.platforms
    .map(
      (p) =>
        `<tr><td><code>${escapeHtml(p.platform)}</code></td><td><strong>${escapeHtml(p.status)}</strong></td><td>${p.passed}</td><td>${p.failed}</td><td>${p.known}</td><td>${p.warned}</td><td>${p.skipped}</td><td>${p.durationMs ? `${(p.durationMs / 1000).toFixed(1)}s` : '-'}</td></tr>`,
    )
    .join('\n')
  const failRows = result.newFailures
    .map(
      (f) =>
        `<li><strong>${escapeHtml(f.platform)}</strong> [<code>${escapeHtml(f.stage)}</code>] ${escapeHtml(f.name)}: <pre>${escapeHtml(f.detail || '')}</pre></li>`,
    )
    .join('\n')
  const warnRows = result.warnings
    .map(
      (w) =>
        `<li><strong>${escapeHtml(w.platform)}</strong> [<code>${escapeHtml(w.stage)}</code>] ${escapeHtml(w.name)}: ${escapeHtml(w.detail || '')}</li>`,
    )
    .join('\n')
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Stimma Release Bake — ${escapeHtml(result.version || result.channel)}</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #111317; color: #e5e7eb; margin: 2rem auto; max-width: 960px; padding: 0 1rem; }
    .badge { display: inline-block; padding: 0.35rem 0.75rem; border-radius: 6px; font-weight: 700; color: #fff; background: ${color}; }
    table { width: 100%; border-collapse: collapse; margin-top: 1rem; }
    th, td { border-bottom: 1px solid #27272a; padding: 0.5rem 0.65rem; text-align: left; }
    pre { background: #18181b; padding: 0.5rem; border-radius: 4px; overflow-x: auto; white-space: pre-wrap; }
    code { color: #5eead4; }
  </style>
</head>
<body>
  <h1>Stimma Release Bake</h1>
  <p><span class="badge">${escapeHtml(result.verdict.toUpperCase())}</span> &nbsp; Channel: <code>${escapeHtml(result.channel)}</code> &nbsp; Version: <code>${escapeHtml(result.version)}</code> &nbsp; Commit: <code>${escapeHtml(result.commit)}</code></p>
  <table>
    <thead><tr><th>Platform</th><th>Verdict</th><th>Pass</th><th>New Fail</th><th>Known</th><th>Warn</th><th>Skip</th><th>Duration</th></tr></thead>
    <tbody>${rows}</tbody>
  </table>
  ${failRows ? `<h2>Blocking Failures</h2><ul>${failRows}</ul>` : ''}
  ${warnRows ? `<h2>Warnings</h2><ul>${warnRows}</ul>` : ''}
</body>
</html>
`
}

function collectReports(dir) {
  const reports = []
  if (!fs.existsSync(dir)) return reports
  const walk = (current) => {
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const full = path.join(current, entry.name)
      if (entry.isDirectory()) walk(full)
      else if (entry.isFile() && entry.name === 'results.json') {
        reports.push(JSON.parse(fs.readFileSync(full, 'utf8')))
      }
    }
  }
  walk(dir)
  return reports
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2)
  let reportsDir = ''
  let outDir = ''
  let expected = []
  let channel = ''
  let version = ''
  let commit = ''
  let knownPath = DEFAULT_KNOWN_ISSUES_PATH
  let requireFullStages = false

  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i]
    if (arg === '--reports') reportsDir = args[++i]
    else if (arg === '--out') outDir = args[++i]
    else if (arg === '--expected') expected = (args[++i] || '').split(',').map((s) => s.trim()).filter(Boolean)
    else if (arg === '--channel') channel = args[++i] || ''
    else if (arg === '--version') version = args[++i] || ''
    else if (arg === '--commit') commit = args[++i] || ''
    else if (arg === '--known-issues') knownPath = args[++i]
    else if (arg === '--require-full-stages') requireFullStages = true
  }
  if (!reportsDir || !outDir) {
    console.error('Usage: node bake/lib/verdict.mjs --reports <dir> --out <dir> --expected <p1,p2,...>')
    process.exit(2)
  }

  const reports = collectReports(reportsDir)
  const knownIssues = loadKnownIssues(knownPath)
  const result = evaluateVerdict({
    reports,
    expectedPlatforms: expected,
    knownIssues,
    requireFullStages,
    channel,
    version,
    commit,
  })

  fs.mkdirSync(outDir, { recursive: true })
  fs.writeFileSync(path.join(outDir, 'verdict.json'), `${JSON.stringify(result, null, 2)}\n`)
  fs.writeFileSync(path.join(outDir, 'report.html'), renderHtmlReport(result))
  const markdown = renderMarkdownSummary(result)
  fs.writeFileSync(path.join(outDir, 'summary.md'), markdown)
  if (process.env.GITHUB_STEP_SUMMARY) {
    fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${markdown}\n`)
  }
  console.log(markdown)
  process.exit(result.verdict === 'blocked' ? 1 : 0)
}
