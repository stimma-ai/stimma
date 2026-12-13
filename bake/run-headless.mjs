#!/usr/bin/env node
/**
 * Self-hosted Headless Docker release bake (amd64 / arm64).
 *
 * Exercises real published headless tarballs against both the fielded older
 * bootstrap image (default 1.0.9) and latest, verifies published minisign
 * signatures against the release public key before local re-signing, runs real
 * old-schema Alembic migrations, drives upgrades via the web UI, and proves
 * corrupt-update errors surface cleanly without losing the running server.
 */

import crypto from 'node:crypto'
import fs from 'node:fs'
import https from 'node:https'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { DEFAULT_UPDATE_BASE_URL, TARGET_SPEC, verifyMinisignEnvelope } from './lib/feeds.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..')
const DEFAULT_PUB_KEY_PATH = path.join(REPO_ROOT, 'packaging', 'headless', 'updater.pub')

const args = process.argv.slice(2)
let platform = process.arch === 'arm64' ? 'headless-arm64' : 'headless-amd64'
let channel = 'beta'
let expectedVersion = ''
let expectedRevision = ''
let fromChannel = 'production'
let oldBootstrapTag = '1.0.9'
let latestBootstrapTag = 'latest'
let baseUrl = process.env.STIMMA_UPDATE_BASE_URL || DEFAULT_UPDATE_BASE_URL
let pubKeyPath = process.env.STIMMA_UPDATE_PUBLIC_KEY || DEFAULT_PUB_KEY_PATH
let outDir = ''
let noFailExit = false
let stages = new Set(['install', 'migrate', 'update', 'update-error'])

for (let i = 0; i < args.length; i += 1) {
  const arg = args[i]
  if (arg === '--platform') platform = args[++i]
  else if (arg === '--channel') channel = args[++i]
  else if (arg === '--version') expectedVersion = args[++i] || ''
  else if (arg === '--revision') expectedRevision = args[++i] || ''
  else if (arg === '--from-channel') fromChannel = args[++i] || 'production'
  else if (arg === '--old-bootstrap') oldBootstrapTag = args[++i] || '1.0.9'
  else if (arg === '--latest-bootstrap') latestBootstrapTag = args[++i] || 'latest'
  else if (arg === '--base-url') baseUrl = args[++i]
  else if (arg === '--pub-key') pubKeyPath = args[++i] || ''
  else if (arg === '--out') outDir = args[++i]
  else if (arg === '--no-fail-exit') noFailExit = true
  else if (arg === '--stages') {
    stages = new Set((args[++i] || '').split(',').map((s) => s.trim()).filter(Boolean))
  }
}

const spec = TARGET_SPEC[platform]
if (!spec || spec.kind !== 'headless') {
  console.error(`Unsupported headless platform: ${platform}`)
  process.exit(2)
}

const started = Date.now()
const runId = `bake-${process.pid}-${Date.now()}`
const bakeLabel = `ai.stimma.bake=${runId}`
const checks = []

function record(stage, name, status, detail = '') {
  checks.push({ stage, name, status, detail })
  console.log(`[${status.toUpperCase().padEnd(4)}] (${stage}) ${name}${detail ? ` — ${detail}` : ''}`)
}

function runCmd(cmd, cmdArgs, options = {}) {
  const res = spawnSync(cmd, cmdArgs, {
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
    ...options,
  })
  if (res.error) {
    if (options.allowFailure) {
      return { status: -1, stdout: '', stderr: String(res.error.message || res.error), error: res.error }
    }
    throw res.error
  }
  if (res.status !== 0 && !options.allowFailure) {
    throw new Error(`${cmd} ${cmdArgs.join(' ')} failed (${res.status}): ${(res.stderr || res.stdout || '').slice(-1500)}`)
  }
  return res
}

function docker(...cmdArgs) {
  return runCmd('docker', cmdArgs).stdout.trim()
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.once('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const port = srv.address().port
      srv.close(() => resolve(port))
    })
  })
}

async function fetchJson(url) {
  const res = await fetch(url, { redirect: 'follow' })
  if (!res.ok) throw new Error(`HTTP ${res.status} fetching ${url}`)
  return res.json()
}

async function downloadFile(url, dest) {
  const res = await fetch(url, { redirect: 'follow' })
  if (!res.ok) throw new Error(`HTTP ${res.status} downloading ${url}`)
  const buf = Buffer.from(await res.arrayBuffer())
  fs.writeFileSync(dest, buf)
  return {
    size: buf.length,
    sha256: crypto.createHash('sha256').update(buf).digest('hex'),
  }
}

async function fetchHeadlessFeed(feedChannel) {
  const url = `${baseUrl.replace(/\/$/, '')}/stimma/${feedChannel}/${spec.feedTarget}/latest.json`
  const envelope = await fetchJson(url)
  const payload = JSON.parse(Buffer.from(envelope.payload, 'base64').toString('utf8'))
  return { url, envelope, payload }
}

function verifyPublishedEnvelopeSignature(envelope, keyPath, label) {
  if (!keyPath || !fs.existsSync(keyPath)) {
    record('install', `${label}: published minisign signature verified`, 'fail', 'release public key file missing')
    return false
  }
  try {
    const publicKeyText = fs.readFileSync(keyPath, 'utf8')
    verifyMinisignEnvelope(envelope, publicKeyText)
    record('install', `${label}: published minisign signature verified`, 'pass')
    return true
  } catch (err) {
    record('install', `${label}: published minisign signature verified`, 'fail', String(err?.message || err))
    return false
  }
}

function resolvePython() {
  const venvPy = path.join(REPO_ROOT, 'backend', '.venv', 'bin', 'python3')
  if (fs.existsSync(venvPy)) return venvPy
  return 'python3'
}

function seedFixtureIntoVolume(volumeName, image, scratchDir) {
  const hostState = path.join(scratchDir, `fixture-${Date.now()}`)
  fs.mkdirSync(hostState, { recursive: true })
  runCmd(resolvePython(), [
    path.join(REPO_ROOT, 'bake', 'fixtures', 'build_old_profile.py'),
    '--data-dir',
    hostState,
  ])
  runCmd('docker', [
    'run',
    '--rm',
    '--label',
    bakeLabel,
    '--user',
    '0:0',
    '-v',
    `${volumeName}:/data`,
    '-v',
    `${hostState}:/seed:ro`,
    '--entrypoint',
    'bash',
    image,
    '-c',
    'mkdir -p /data/state && cp -a /seed/. /data/state/ && chown -R 1000:1000 /data/state',
  ])
  return JSON.parse(fs.readFileSync(path.join(hostState, 'bake-fixture-manifest.json'), 'utf8'))
}

async function waitForStatus(containerName, predicate, label, timeoutMs = 240_000) {
  const deadline = Date.now() + timeoutMs
  let lastState = null
  while (Date.now() < deadline) {
    const res = runCmd('docker', ['exec', containerName, 'stimma-server', 'status'], { allowFailure: true })
    if (res.status === 0) {
      try {
        lastState = JSON.parse(res.stdout.trim())
        if (predicate(lastState)) return lastState
      } catch {
        // supervisor still initializing
      }
    } else {
      const running = runCmd('docker', ['inspect', containerName, '--format', '{{.State.Running}}'], {
        allowFailure: true,
      }).stdout.trim()
      if (running !== 'true') {
        const logs = runCmd('docker', ['logs', '--tail', '80', containerName], { allowFailure: true })
        throw new Error(`Container exited before ${label}: ${logs.stdout}\n${logs.stderr}`)
      }
    }
    await new Promise((r) => setTimeout(r, 2000))
  }
  const logs = runCmd('docker', ['logs', '--tail', '80', containerName], { allowFailure: true })
  throw new Error(`Timed out waiting for ${label}; last=${JSON.stringify(lastState)}\n${logs.stdout}\n${logs.stderr}`)
}

function verifyMigrationsAndData(containerName, port, stageName, manifest) {
  const verifyScript = `
import json, sqlite3, urllib.request
from pathlib import Path
from alembic.script import ScriptDirectory
from utils.migrations import get_alembic_config

with urllib.request.urlopen(f'http://127.0.0.1:${port}/', timeout=15) as resp:
    assert resp.status == 200, f'health status {resp.status}'

with urllib.request.urlopen(f'http://127.0.0.1:${port}/api/profiles', timeout=15) as resp:
    assert resp.status == 200, f'profiles status {resp.status}'
    profiles = json.loads(resp.read().decode('utf-8')).get('profiles', [])

manifest = json.loads(Path('/data/state/bake-fixture-manifest.json').read_text())
assert len(profiles) >= len(manifest['profiles']), f'expected >= {len(manifest["profiles"])} profiles, got {profiles}'
by_name = {p.get('name'): p for p in profiles}
assert 'Default' in by_name and 'Bake Secondary' in by_name, f'missing expected fixture profiles in {by_name.keys()}'

for profile in profiles:
    pid = profile['id']
    db_path = f'/data/state/{pid}/stimma_v1.db'
    heads = set(ScriptDirectory.from_config(get_alembic_config(db_path)).get_heads())
    conn = sqlite3.connect(db_path)
    rev = conn.execute('SELECT version_num FROM alembic_version').fetchone()[0]
    p_cnt = conn.execute('SELECT count(*) FROM projects').fetchone()[0]
    c_cnt = conn.execute('SELECT count(*) FROM collections').fetchone()[0]
    m_cnt = conn.execute('SELECT count(*) FROM media_items').fetchone()[0]
    conn.close()
    assert rev in heads, f'{pid}: expected head {heads}, got {rev}'
    assert p_cnt >= 1 and c_cnt >= 1 and m_cnt >= 1, f'{pid}: fixture rows missing'

default_pid = by_name['Default']['id']
get_req = urllib.request.Request(
    f'http://127.0.0.1:${port}/api/collections',
    headers={'X-Profile-ID': default_pid},
)
with urllib.request.urlopen(get_req, timeout=15) as resp:
    assert resp.status == 200, f'collections status {resp.status}'
    body = resp.read().decode('utf-8')
    assert 'Bake Collection (default)' in body, 'seeded collection missing from API'

post_req = urllib.request.Request(
    f'http://127.0.0.1:${port}/api/collections',
    data=json.dumps({'name': 'Bake Post-Update Write Check'}).encode('utf-8'),
    headers={'Content-Type': 'application/json', 'X-Profile-ID': default_pid},
    method='POST',
)
with urllib.request.urlopen(post_req, timeout=15) as resp:
    assert resp.status in (200, 201), f'write status {resp.status}'
print('OK')
`
  const res = runCmd(
    'docker',
    [
      'exec',
      '-e',
      'PYTHONPATH=/data/app/current/backend',
      containerName,
      '/data/app/current/python/bin/python3',
      '-c',
      verifyScript,
    ],
    { allowFailure: true },
  )
  if (res.status === 0 && res.stdout.includes('OK')) {
    record(stageName, 'migrations reached head & fixture read/write succeeded', 'pass', `${manifest.profiles.length} profiles`)
  } else {
    record(
      stageName,
      'migrations reached head & fixture read/write succeeded',
      'fail',
      (res.stderr || res.stdout || '').slice(-1000),
    )
  }
}

async function triggerUpdateViaWebUi(port) {
  let browser
  try {
    const req = createRequire(path.join(REPO_ROOT, 'frontend', 'package.json'))
    const playwright = req('playwright')
    browser = await playwright.chromium.launch({ headless: true })
  } catch (err) {
    return { clicked: false, reason: `playwright/chromium unavailable: ${String(err?.message || err).split('\n')[0]}` }
  }
  try {
    const page = await browser.newPage()
    const errors = []
    page.on('pageerror', (err) => errors.push(err.message))
    const baseURL = `http://127.0.0.1:${port}`
    await page.addLocatorHandler(page.getByTestId('readiness-dismiss'), async (dismiss) => {
      await dismiss.click()
    })
    // Resolve the live profile and settings namespace directly from the backend
    // before loading /browse (no localStorage wait race; handles empty bundle_id
    // on headless servers as well as namespaced prefixes on newer builds).
    let profileId = ''
    let bundleId = ''
    let sandbox = 'default'
    const profilesResp = await page.request.get(`${baseURL}/api/profiles`)
    if (profilesResp.ok()) {
      const data = await profilesResp.json()
      const profiles = Array.isArray(data?.profiles) ? data.profiles : []
      const target = profiles.find((p) => p.name === 'Default') || profiles[0]
      if (target?.id) profileId = String(target.id)
    }
    if (profileId) {
      const settingsResp = await page.request.get(`${baseURL}/api/settings`, {
        headers: { 'X-Profile-ID': profileId },
      })
      if (settingsResp.ok()) {
        const settings = await settingsResp.json()
        bundleId = String(settings?.bundle_id || '')
        sandbox = String(settings?.sandbox || 'default')
      }
      await page.request
        .post(`${baseURL}/api/settings/setup-wizard-seen`, {
          headers: { 'X-Profile-ID': profileId },
        })
        .catch(() => {})
    }
    await page.addInitScript(
      ({ pid, bid, sb }) => {
        if (pid) localStorage.setItem('profileId', pid)
        localStorage.setItem('stimma_bundle_id', bid)
        localStorage.setItem('stimma_sandbox', sb)
        const prefixes = new Set(['stimma'])
        if (bid) prefixes.add(`stimma_${bid}_${sb}`)
        for (const prefix of prefixes) {
          localStorage.setItem(`${prefix}_global_onboarding_completed`, '1')
          if (pid) localStorage.setItem(`${prefix}_${pid}_last_route`, '/browse')
        }
      },
      { pid: profileId, bid: bundleId, sb: sandbox },
    )
    await page.goto(`${baseURL}/browse`, { waitUntil: 'domcontentloaded', timeout: 30_000 })
    const topbarBtn = page.locator('[data-update-controls]').getByRole('button', { name: /Update server/i }).first()
    try {
      await topbarBtn.waitFor({ state: 'visible', timeout: 25_000 })
      await topbarBtn.click()
      return { clicked: true, errors }
    } catch {
      // Fallback for Settings -> Stimma server card when topbar pill isn't shown yet.
      const settingsBtn = page.getByRole('button', { name: 'Settings', exact: true }).first()
      if (await settingsBtn.isVisible().catch(() => false)) {
        await settingsBtn.click()
        const serverTab = page.getByRole('button', { name: /Stimma server/i }).first()
        if (await serverTab.isVisible().catch(() => false)) {
          await serverTab.click()
          const cardBtn = page.getByRole('button', { name: /Update server/i }).first()
          await cardBtn.waitFor({ state: 'visible', timeout: 15_000 })
          await cardBtn.click()
          return { clicked: true, errors }
        }
      }
      const btnTexts = await page
        .locator('button')
        .allInnerTexts()
        .then((texts) => texts.map((t) => t.trim()).filter(Boolean).slice(0, 15))
        .catch(() => [])
      throw new Error(`Update server button not visible at ${page.url()} (buttons: ${btnTexts.join(', ')})`)
    }
  } finally {
    await browser.close().catch(() => {})
  }
}

function cleanupDocker() {
  try {
    const cRes = runCmd('docker', ['ps', '-aq', '--filter', `label=${bakeLabel}`], { allowFailure: true })
    if (cRes.status === 0) {
      const containers = cRes.stdout.split(/\s+/).filter(Boolean)
      if (containers.length > 0) {
        runCmd('docker', ['rm', '-f', ...containers], { allowFailure: true })
      }
    }
    const vRes = runCmd('docker', ['volume', 'ls', '-q', '--filter', `label=${bakeLabel}`], { allowFailure: true })
    if (vRes.status === 0) {
      const volumes = vRes.stdout.split(/\s+/).filter(Boolean)
      if (volumes.length > 0) {
        runCmd('docker', ['volume', 'rm', '-f', ...volumes], { allowFailure: true })
      }
    }
  } catch {
    // Never let cleanup mask or suppress results.json output.
  }
}

function startLocalHttpsFeed(scratchDir, image) {
  const cert = path.join(scratchDir, 'cert.pem')
  const key = path.join(scratchDir, 'tls.key')
  runCmd('openssl', [
    'req',
    '-x509',
    '-newkey',
    'rsa:2048',
    '-nodes',
    '-keyout',
    key,
    '-out',
    cert,
    '-days',
    '1',
    '-subj',
    '/CN=localhost',
    '-addext',
    'subjectAltName=DNS:localhost,IP:127.0.0.1',
  ])
  const uidGid = `${process.getuid()}:${process.getgid()}`
  runCmd('docker', [
    'run',
    '--rm',
    '--label',
    bakeLabel,
    '--user',
    uidGid,
    '-v',
    `${scratchDir}:/fixture`,
    '--entrypoint',
    'minisign',
    image,
    '-G',
    '-W',
    '-p',
    '/fixture/test.pub',
    '-s',
    '/fixture/test.key',
  ])

  const publicDir = path.join(scratchDir, 'public')
  fs.mkdirSync(publicDir, { recursive: true })

  const server = https.createServer(
    { key: fs.readFileSync(key), cert: fs.readFileSync(cert) },
    (req, res) => {
      const reqPath = decodeURIComponent((req.url || '/').split('?')[0])
      const target = path.join(publicDir, reqPath.replace(/^\/+/, ''))
      if (!target.startsWith(publicDir) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
        res.writeHead(404).end()
        return
      }
      const stat = fs.statSync(target)
      res.writeHead(200, { 'Content-Length': stat.size })
      if (req.method === 'HEAD') res.end()
      else fs.createReadStream(target).pipe(res)
    },
  )

  return new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const feedPort = server.address().port
      const feedBase = `https://localhost:${feedPort}`
      const publishManifest = (branchName, manifestObj) => {
        const feedDir = path.join(publicDir, 'stimma', branchName, spec.feedTarget)
        fs.mkdirSync(feedDir, { recursive: true })
        const payloadPath = path.join(scratchDir, 'manifest.json')
        fs.writeFileSync(payloadPath, JSON.stringify(manifestObj))
        runCmd('docker', [
          'run',
          '--rm',
          '--label',
          bakeLabel,
          '--user',
          uidGid,
          '-v',
          `${scratchDir}:/fixture`,
          '--entrypoint',
          'minisign',
          image,
          '-Sm',
          '/fixture/manifest.json',
          '-s',
          '/fixture/test.key',
        ])
        const envelope = {
          payload: fs.readFileSync(payloadPath).toString('base64'),
          signature: fs.readFileSync(`${payloadPath}.minisig`).toString('base64'),
        }
        fs.writeFileSync(path.join(feedDir, 'latest.json'), JSON.stringify(envelope))
      }
      resolve({ server, cert, pubKey: path.join(scratchDir, 'test.pub'), publicDir, feedBase, publishManifest })
    })
  })
}

const scratch = fs.mkdtempSync(path.join(process.env.TMPDIR || process.env.RUNNER_TEMP || os.tmpdir(), 'stimma-headless-bake-'))
let localFeed = null

try {
  // 1. Resolve and cryptographically verify candidate package from published R2 feed.
  const latestImage = `ghcr.io/stimma-ai/stimma-server:${latestBootstrapTag}`
  docker('pull', latestImage)

  const candidateFeed = await fetchHeadlessFeed(channel)
  if (expectedVersion && candidateFeed.payload.version !== expectedVersion) {
    record('install', 'candidate feed matches requested version', 'fail', `feed=${candidateFeed.payload.version} expected=${expectedVersion}`)
  } else {
    record('install', 'candidate headless manifest resolved', 'pass', `version=${candidateFeed.payload.version}`)
  }
  const candidateSigOk = verifyPublishedEnvelopeSignature(candidateFeed.envelope, pubKeyPath, 'candidate')
  if (!candidateSigOk) {
    throw new Error('Candidate headless manifest signature verification failed; aborting before download')
  }
  if (expectedRevision) {
    const revMatches = candidateFeed.payload.revision === expectedRevision
    record(
      'install',
      `candidate signed revision matches ${expectedRevision.slice(0, 12)}`,
      revMatches ? 'pass' : 'fail',
      `feed=${candidateFeed.payload.revision || '(missing)'} expected=${expectedRevision}`,
    )
    if (!revMatches) {
      throw new Error('Candidate headless manifest revision mismatch; aborting before download')
    }
  }

  const candidateTar = path.join(scratch, 'candidate.tar.gz')
  const candidateDl = await downloadFile(candidateFeed.payload.url, candidateTar)
  if (candidateDl.sha256 !== candidateFeed.payload.sha256) {
    record('install', 'candidate tarball sha256 verified', 'fail', `got ${candidateDl.sha256}`)
    throw new Error('Candidate tarball digest mismatch')
  }
  record('install', 'candidate tarball downloaded and verified', 'pass', `${candidateDl.size} bytes`)

  localFeed = await startLocalHttpsFeed(scratch, latestImage)
  fs.copyFileSync(candidateTar, path.join(localFeed.publicDir, 'candidate.tar.gz'))

  // 2. Stage: install + migrate on latest bootstrap image.
  if (stages.has('install') || stages.has('migrate')) {
    const vol = `${runId}-install`
    const cname = `${runId}-install`
    const port = await getFreePort()
    docker('volume', 'create', '--label', bakeLabel, vol)
    const fixture = seedFixtureIntoVolume(vol, latestImage, scratch)
    localFeed.publishManifest(channel, {
      ...candidateFeed.payload,
      url: `${localFeed.feedBase}/candidate.tar.gz`,
      sha256: candidateDl.sha256,
    })

    docker(
      'run',
      '-d',
      '--name',
      cname,
      '--label',
      bakeLabel,
      '--network',
      'host',
      '--security-opt',
      `seccomp=${path.join(REPO_ROOT, 'packaging', 'headless', 'render-seccomp.json')}`,
      '-v',
      `${vol}:/data`,
      '-v',
      `${localFeed.pubKey}:/opt/stimma/updater.pub:ro`,
      '-v',
      `${localFeed.cert}:/opt/stimma/test-ca.pem:ro`,
      '-e',
      'SSL_CERT_FILE=/opt/stimma/test-ca.pem',
      '-e',
      `STIMMA_UPDATE_BASE_URL=${localFeed.feedBase}`,
      '-e',
      `STIMMA_CLOUD_BASE_URL=${localFeed.feedBase}`,
      '-e',
      `STIMMA_LOCAL_PORT=${port}`,
      '-e',
      `BRANCH=${channel}`,
      latestImage,
    )

    try {
      const state = await waitForStatus(
        cname,
        (s) => s.status === 'ready' && s.version === candidateFeed.payload.version,
        `ready on ${candidateFeed.payload.version}`,
      )
      record('install', 'candidate container booted to ready', 'pass', `bootstrap=${state.bootstrapVersion}`)
      verifyMigrationsAndData(cname, port, 'migrate', fixture)

      docker('restart', '--time', '60', cname)
      await waitForStatus(
        cname,
        (s) => s.status === 'ready' && s.version === candidateFeed.payload.version,
        'post-restart ready',
      )
      record('install', 'container survived clean restart', 'pass')
    } catch (err) {
      record('install', 'candidate install and migration', 'fail', String(err?.message || err))
    } finally {
      runCmd('docker', ['rm', '-f', cname], { allowFailure: true })
      runCmd('docker', ['volume', 'rm', '-f', vol], { allowFailure: true })
    }
  }

  // 3. Stage: real upgrade from fielded older bootstrap (1.0.9) + latest -> candidate!
  // Fails closed if baseline feed, signature, digest, distinct version, or old bootstrap image fails.
  if (stages.has('update')) {
    let oldFeed = null
    try {
      const fetched = await fetchHeadlessFeed(fromChannel)
      const oldSigOk = verifyPublishedEnvelopeSignature(fetched.envelope, pubKeyPath, `baseline (${fromChannel})`)
      if (oldSigOk) {
        oldFeed = fetched
      }
    } catch (err) {
      record('update', `resolve ${fromChannel} start package`, 'fail', String(err?.message || err))
    }

    if (oldFeed && oldFeed.payload.version === candidateFeed.payload.version) {
      record(
        'update',
        'baseline version must differ from candidate',
        'fail',
        `both ${fromChannel} and ${channel} are at ${candidateFeed.payload.version}`,
      )
    } else if (oldFeed) {
      const oldTar = path.join(scratch, 'old.tar.gz')
      const oldDl = await downloadFile(oldFeed.payload.url, oldTar)
      if (oldDl.sha256 !== oldFeed.payload.sha256) {
        record(
          'update',
          `baseline (${fromChannel}) tarball sha256 verified`,
          'fail',
          `got ${oldDl.sha256} expected ${oldFeed.payload.sha256}`,
        )
        oldFeed = null
      } else {
        record('update', `baseline (${fromChannel}) tarball sha256 verified`, 'pass', `${oldDl.size} bytes`)
        fs.copyFileSync(oldTar, path.join(localFeed.publicDir, 'old.tar.gz'))
      }
    }

    if (oldFeed && oldFeed.payload.version !== candidateFeed.payload.version) {
      const oldImage = `ghcr.io/stimma-ai/stimma-server:${oldBootstrapTag}`
      const pullRes = runCmd('docker', ['pull', oldImage], { allowFailure: true })
      const bootstrapList = [{ tag: latestBootstrapTag, image: latestImage }]
      if (pullRes.status === 0) {
        bootstrapList.unshift({ tag: oldBootstrapTag, image: oldImage })
      } else {
        record(
          'update',
          `pull pinned older bootstrap image ${oldImage}`,
          'fail',
          (pullRes.stderr || pullRes.stdout || 'pull failed').trim(),
        )
      }

      for (const boot of bootstrapList) {
        const suffix = boot.tag.replace(/[^a-zA-Z0-9-]/g, '')
        const vol = `${runId}-upd-${suffix}`
        const cname = `${runId}-upd-${suffix}`
        const port = await getFreePort()
        docker('volume', 'create', '--label', bakeLabel, vol)
        const fixture = seedFixtureIntoVolume(vol, boot.image, scratch)

        localFeed.publishManifest(channel, {
          ...oldFeed.payload,
          branch: channel,
          url: `${localFeed.feedBase}/old.tar.gz`,
          sha256: oldFeed.payload.sha256,
        })

        docker(
          'run',
          '-d',
          '--name',
          cname,
          '--label',
          bakeLabel,
          '--network',
          'host',
          '--security-opt',
          `seccomp=${path.join(REPO_ROOT, 'packaging', 'headless', 'render-seccomp.json')}`,
          '-v',
          `${vol}:/data`,
          '-v',
          `${localFeed.pubKey}:/opt/stimma/updater.pub:ro`,
          '-v',
          `${localFeed.cert}:/opt/stimma/test-ca.pem:ro`,
          '-e',
          'SSL_CERT_FILE=/opt/stimma/test-ca.pem',
          '-e',
          `STIMMA_UPDATE_BASE_URL=${localFeed.feedBase}`,
          '-e',
          `STIMMA_CLOUD_BASE_URL=${localFeed.feedBase}`,
          '-e',
          `STIMMA_LOCAL_PORT=${port}`,
          '-e',
          `BRANCH=${channel}`,
          boot.image,
        )

        try {
          await waitForStatus(
            cname,
            (s) => s.status === 'ready' && s.version === oldFeed.payload.version,
            `bootstrap ${boot.tag} ready on ${oldFeed.payload.version}`,
          )
          localFeed.publishManifest(channel, {
            ...candidateFeed.payload,
            branch: channel,
            url: `${localFeed.feedBase}/candidate.tar.gz`,
            sha256: candidateDl.sha256,
          })
          docker('exec', cname, 'stimma-server', 'check')
          await waitForStatus(
            cname,
            (s) => s.availableVersion === candidateFeed.payload.version,
            `update discovered (${candidateFeed.payload.version})`,
            60_000,
          )

          const uiResult = await triggerUpdateViaWebUi(port)
          if (uiResult.clicked) {
            record('update', `bootstrap ${boot.tag}: clicked web UI "Update server"`, 'pass')
          } else {
            record('update', `bootstrap ${boot.tag}: web UI click`, 'warn', `${uiResult.reason}; fell back to control socket`)
            docker('exec', cname, 'stimma-server', 'update')
          }

          await waitForStatus(
            cname,
            (s) => s.status === 'ready' && s.version === candidateFeed.payload.version,
            `bootstrap ${boot.tag} upgraded to ${candidateFeed.payload.version}`,
          )
          record(
            'update',
            `bootstrap ${boot.tag}: ${oldFeed.payload.version} -> ${candidateFeed.payload.version} ready`,
            'pass',
          )
          verifyMigrationsAndData(cname, port, 'update', fixture)
        } catch (err) {
          record(
            'update',
            `bootstrap ${boot.tag}: ${oldFeed.payload.version} -> ${candidateFeed.payload.version}`,
            'fail',
            String(err?.message || err),
          )
        } finally {
          runCmd('docker', ['rm', '-f', cname], { allowFailure: true })
          runCmd('docker', ['volume', 'rm', '-f', vol], { allowFailure: true })
        }
      }
    }
  }

  // 4. Stage: negative check — queued corrupt update must report digest mismatch while keeping the running server alive.
  if (stages.has('update-error')) {
    const vol = `${runId}-neg`
    const cname = `${runId}-neg`
    const port = await getFreePort()
    docker('volume', 'create', '--label', bakeLabel, vol)
    localFeed.publishManifest(channel, {
      ...candidateFeed.payload,
      url: `${localFeed.feedBase}/candidate.tar.gz`,
      sha256: candidateDl.sha256,
    })

    docker(
      'run',
      '-d',
      '--name',
      cname,
      '--label',
      bakeLabel,
      '--network',
      'host',
      '--security-opt',
      `seccomp=${path.join(REPO_ROOT, 'packaging', 'headless', 'render-seccomp.json')}`,
      '-v',
      `${vol}:/data`,
      '-v',
      `${localFeed.pubKey}:/opt/stimma/updater.pub:ro`,
      '-v',
      `${localFeed.cert}:/opt/stimma/test-ca.pem:ro`,
      '-e',
      'SSL_CERT_FILE=/opt/stimma/test-ca.pem',
      '-e',
      `STIMMA_UPDATE_BASE_URL=${localFeed.feedBase}`,
      '-e',
      `STIMMA_CLOUD_BASE_URL=${localFeed.feedBase}`,
      '-e',
      `STIMMA_LOCAL_PORT=${port}`,
      '-e',
      `BRANCH=${channel}`,
      latestImage,
    )

    try {
      await waitForStatus(
        cname,
        (s) => s.status === 'ready' && s.version === candidateFeed.payload.version,
        'negative-check baseline ready',
      )
      localFeed.publishManifest(channel, {
        ...candidateFeed.payload,
        version: '99.0.0-bake.bad',
        url: `${localFeed.feedBase}/candidate.tar.gz`,
        sha256: '0'.repeat(64),
      })
      // Update request must be accepted (exit 0); supervisor processes asynchronously.
      docker('exec', cname, 'stimma-server', 'update')
      const errState = await waitForStatus(
        cname,
        (s) => typeof s.error === 'string' && /Package digest mismatch/i.test(s.error),
        'Package digest mismatch surfaced in supervisor status',
        60_000,
      )
      const healthRes = await fetch(`http://127.0.0.1:${port}/`)
      const ok = errState.version === candidateFeed.payload.version && healthRes.status === 200
      record(
        'update-error',
        'corrupt update surfaced Package digest mismatch while keeping server healthy',
        ok ? 'pass' : 'fail',
        `status=${errState.status} version=${errState.version} http=${healthRes.status} error=${errState.error}`,
      )
    } catch (err) {
      record('update-error', 'corrupt update error surfacing', 'fail', String(err?.message || err))
    } finally {
      runCmd('docker', ['rm', '-f', cname], { allowFailure: true })
      runCmd('docker', ['volume', 'rm', '-f', vol], { allowFailure: true })
    }
  }
} catch (err) {
  record('install', 'headless bake aborted', 'fail', String(err?.message || err))
} finally {
  if (localFeed) {
    try {
      localFeed.server.closeAllConnections?.()
      localFeed.server.close()
    } catch {
      // ignore close errors
    }
  }
  cleanupDocker()
  try {
    fs.rmSync(scratch, { recursive: true, force: true })
  } catch {
    // ignore cleanup errors so results.json is still written
  }
}

const report = {
  platform,
  channel,
  version: expectedVersion,
  durationMs: Date.now() - started,
  checks,
}
if (outDir) {
  fs.mkdirSync(outDir, { recursive: true })
  fs.writeFileSync(path.join(outDir, 'results.json'), `${JSON.stringify(report, null, 2)}\n`)
}

const anyFail = checks.some((c) => c.status === 'fail')
process.exit(!noFailExit && anyFail ? 1 : 0)
