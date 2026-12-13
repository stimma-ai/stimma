#!/usr/bin/env node
/**
 * Standalone R2 release-feed verifier for all 6 Stimma platforms.
 */

import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  DEFAULT_UPDATE_BASE_URL,
  TARGET_SPEC,
  verifyMinisignEnvelope,
  verifyTargetFeed,
} from './lib/feeds.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..')
const DEFAULT_PUB_KEY_PATH = path.join(REPO_ROOT, 'packaging', 'headless', 'updater.pub')

const args = process.argv.slice(2)
let channel = 'beta'
let expectedVersion = ''
let expectedRevision = ''
let baseUrl = process.env.STIMMA_UPDATE_BASE_URL || DEFAULT_UPDATE_BASE_URL
let outDir = ''
let pubKeyPath = process.env.STIMMA_UPDATE_PUBLIC_KEY || DEFAULT_PUB_KEY_PATH
let noFailExit = false
let targets = Object.keys(TARGET_SPEC)

for (let i = 0; i < args.length; i += 1) {
  const arg = args[i]
  if (arg === '--channel') channel = args[++i]
  else if (arg === '--version') expectedVersion = args[++i] || ''
  else if (arg === '--revision') expectedRevision = args[++i] || ''
  else if (arg === '--base-url') baseUrl = args[++i]
  else if (arg === '--out') outDir = args[++i]
  else if (arg === '--pub-key') pubKeyPath = args[++i] || ''
  else if (arg === '--no-fail-exit') noFailExit = true
  else if (arg === '--targets') targets = (args[++i] || '').split(',').map((s) => s.trim()).filter(Boolean)
}

function makeMinisignVerifier(keyFile) {
  if (!keyFile) return null
  const publicKeyText = fs.readFileSync(keyFile, 'utf8')
  return (envelope) => verifyMinisignEnvelope(envelope, publicKeyText)
}

const started = Date.now()
const verifier = makeMinisignVerifier(pubKeyPath)
const checks = []
for (const platform of targets) {
  const platformChecks = await verifyTargetFeed({
    platform,
    channel,
    expectedVersion,
    expectedRevision,
    baseUrl,
    verifyHeadlessSignature: verifier,
  })
  checks.push(...platformChecks)
}

const report = {
  platform: 'feed',
  channel,
  version: expectedVersion,
  durationMs: Date.now() - started,
  checks,
}

if (outDir) {
  fs.mkdirSync(outDir, { recursive: true })
  fs.writeFileSync(path.join(outDir, 'results.json'), `${JSON.stringify(report, null, 2)}\n`)
}

let failed = 0
for (const check of checks) {
  const tag = check.status.toUpperCase().padEnd(4)
  console.log(`[${tag}] ${check.name} — ${check.detail}`)
  if (check.status === 'fail') failed += 1
}

process.exit(!noFailExit && failed > 0 ? 1 : 0)
