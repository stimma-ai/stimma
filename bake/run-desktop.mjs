#!/usr/bin/env node
/**
 * Release bake runner for Desktop platforms (linux-x64, linux-arm64, windows-x64, macos-arm64).
 *
 * Installs real published desktop artifacts in an isolated environment, runs
 * real old-schema Alembic migrations (collections01 -> head), verifies backend
 * read/write and Playwright CDP renderer smoke, checks per-channel updater
 * cache isolation, exercises graceful zero-orphan quit, and runs real prior ->
 * candidate upgrades with full post-update startup + version verification.
 */

import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { execSync, spawn, spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { DEFAULT_UPDATE_BASE_URL, resolveMacSameChannelBaseline, TARGET_SPEC } from './lib/feeds.mjs'
import {
  formatChildDiagnostics,
  readMacShipItDiagnostics,
  snapshotMacShipItOffsets,
} from './lib/diagnostics.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..')

const args = process.argv.slice(2)
let platform =
  process.platform === 'win32'
    ? 'windows-x64'
    : process.platform === 'darwin'
      ? 'macos-arm64'
      : process.arch === 'arm64'
        ? 'linux-arm64'
        : 'linux-x64'
let channel = 'beta'
let expectedVersion = ''
let fromChannel = 'production'
let baseUrl = process.env.STIMMA_UPDATE_BASE_URL || DEFAULT_UPDATE_BASE_URL
let outDir = ''
let noFailExit = false
let stages = new Set(['install', 'migrate', 'channels', 'smoke', 'update'])

for (let i = 0; i < args.length; i += 1) {
  const arg = args[i]
  if (arg === '--platform') platform = args[++i]
  else if (arg === '--channel') channel = args[++i]
  else if (arg === '--version') expectedVersion = args[++i] || ''
  else if (arg === '--from-channel') fromChannel = args[++i] || 'production'
  else if (arg === '--base-url') baseUrl = args[++i]
  else if (arg === '--out') outDir = args[++i]
  else if (arg === '--no-fail-exit') noFailExit = true
  else if (arg === '--stages') {
    stages = new Set((args[++i] || '').split(',').map((s) => s.trim()).filter(Boolean))
  }
}

const spec = TARGET_SPEC[platform]
if (!spec || spec.kind !== 'desktop') {
  console.error(`Unsupported desktop platform: ${platform}`)
  process.exit(2)
}

const started = Date.now()
const runId = `bake-${process.pid}-${Date.now()}`
const checks = []
let scratch = ''
let preserveScratch = false
let activeMacShipItBundleId = null

function sanitizeDetail(text) {
  let out = String(text ?? '')
  const home = os.homedir()
  if (scratch) out = out.split(scratch).join('<scratch>')
  if (home) {
    out = out.split(home).join('<home>')
    const encodedHome = encodeURI(home)
    if (encodedHome !== home) out = out.split(encodedHome).join('<home>')
  }
  return out
}

function record(stage, name, status, detail = '') {
  const cleanDetail = sanitizeDetail(detail)
  checks.push({ stage, name, status, detail: cleanDetail })
  console.log(`[${status.toUpperCase().padEnd(4)}] (${stage}) ${name}${cleanDetail ? ` — ${cleanDetail}` : ''}`)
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
  return buf.length
}

function resolvePython() {
  if (process.env.STIMMA_BAKE_PYTHON && fs.existsSync(process.env.STIMMA_BAKE_PYTHON)) {
    return process.env.STIMMA_BAKE_PYTHON
  }
  const winVenv = path.join(REPO_ROOT, 'backend', '.venv', 'Scripts', 'python.exe')
  if (fs.existsSync(winVenv)) return winVenv
  const unixVenv = path.join(REPO_ROOT, 'backend', '.venv', 'bin', 'python3')
  if (fs.existsSync(unixVenv)) return unixVenv
  return process.platform === 'win32' ? 'python' : 'python3'
}

function makeScratchRoot() {
  // Keep scratch short and disk-backed on Linux/macOS so Electron's
  // SingletonSocket (<TMPDIR>/org.chromium.Chromium.XXXXXX/SingletonSocket)
  // stays well under Linux's 107-byte AF_UNIX path limit and macOS avoids
  // /tmp -> /private/tmp symlinks.
  const base =
    process.platform === 'win32'
      ? process.env.TMPDIR || process.env.RUNNER_TEMP || os.tmpdir()
      : path.join(os.homedir(), '.cache', 'sb')
  fs.mkdirSync(base, { recursive: true })
  return fs.mkdtempSync(path.join(base, 'r-'))
}

function productNameForChannel(ch) {
  if (ch === 'production') return 'Stimma'
  if (ch === 'beta') return 'Stimma Beta'
  if (ch === 'canary') return 'Stimma Canary'
  return 'Stimma Debug'
}

function expectedCacheDirName(ch) {
  if (ch === 'production') return 'stimma-shell-updater'
  if (ch === 'beta') return 'stimma-beta-shell-updater'
  if (ch === 'canary') return 'stimma-canary-shell-updater'
  return 'stimma-debug-shell-updater'
}

function readCacheDirFromYml(ymlPath) {
  if (!fs.existsSync(ymlPath)) return null
  const text = fs.readFileSync(ymlPath, 'utf8')
  const match = /^updaterCacheDirName:[ \t]*(.+?)[ \t]*$/m.exec(text)
  return match ? match[1].replace(/^['"]|['"]$/g, '') : null
}

function installArtifact(artifactPath, installDir, ch) {
  fs.mkdirSync(installDir, { recursive: true })
  if (platform.startsWith('linux-')) {
    const dest = path.join(installDir, path.basename(artifactPath))
    fs.copyFileSync(artifactPath, dest)
    fs.chmodSync(dest, 0o755)
    return { binary: dest, root: installDir, appUpdateYml: null, channel: ch }
  }
  if (platform === 'windows-x64') {
    // electron/build/installer.nsh customInit always installs to %LOCALAPPDATA%\<ProductName>.
    // Windows bake runs on a disposable clean VM (windows-latest), so installing to the
    // real user path tests the exact production NSIS layout safely.
    const realInstallDir = path.join(
      process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'),
      productNameForChannel(ch),
    )
    runCmd(artifactPath, ['/S'])
    if (!fs.existsSync(realInstallDir)) {
      throw new Error(`NSIS installer did not create expected directory ${realInstallDir}`)
    }
    const exe = fs
      .readdirSync(realInstallDir)
      .find((name) => name.toLowerCase().endsWith('.exe') && !name.toLowerCase().includes('uninstall'))
    if (!exe) throw new Error(`No Stimma .exe found after NSIS install in ${realInstallDir}`)
    const uninstaller = fs
      .readdirSync(realInstallDir)
      .find((name) => name.toLowerCase().startsWith('uninstall') && name.toLowerCase().endsWith('.exe'))
    return {
      binary: path.join(realInstallDir, exe),
      root: realInstallDir,
      uninstaller: uninstaller ? path.join(realInstallDir, uninstaller) : null,
      appUpdateYml: path.join(realInstallDir, 'resources', 'app-update.yml'),
      channel: ch,
    }
  }
  // macOS DMG -> mount read-only, ditto .app into scratch, detach.
  const attach = runCmd('hdiutil', ['attach', '-nobrowse', '-readonly', artifactPath]).stdout
  const mountLine = attach.split(/\r?\n/).find((l) => l.includes('/Volumes/'))
  const mountPoint = mountLine?.split('\t').pop()?.trim()
  if (!mountPoint) throw new Error(`Could not find DMG mount point for ${artifactPath}`)
  try {
    const appName = fs.readdirSync(mountPoint).find((name) => name.endsWith('.app'))
    if (!appName) throw new Error(`No .app bundle inside ${mountPoint}`)
    const bundleDest = path.join(installDir, appName)
    runCmd('ditto', [path.join(mountPoint, appName), bundleDest])
    const execName = runCmd('defaults', ['read', path.join(bundleDest, 'Contents', 'Info.plist'), 'CFBundleExecutable']).stdout.trim()
    const bundleId = runCmd('defaults', ['read', path.join(bundleDest, 'Contents', 'Info.plist'), 'CFBundleIdentifier'], { allowFailure: true }).stdout.trim()
    return {
      binary: path.join(bundleDest, 'Contents', 'MacOS', execName),
      bundle: bundleDest,
      bundleId: bundleId || null,
      root: installDir,
      appUpdateYml: path.join(bundleDest, 'Contents', 'Resources', 'app-update.yml'),
      channel: ch,
    }
  } finally {
    runCmd('hdiutil', ['detach', mountPoint], { allowFailure: true })
  }
}

function findWindowsInstallInDir(dir, ch) {
  if (!fs.existsSync(dir)) return null
  const entries = fs.readdirSync(dir)
  const exe = entries.find((name) => name.toLowerCase().endsWith('.exe') && !name.toLowerCase().includes('uninstall'))
  if (!exe) return null
  const uninstaller = entries.find(
    (name) => name.toLowerCase().startsWith('uninstall') && name.toLowerCase().endsWith('.exe'),
  )
  return {
    binary: path.join(dir, exe),
    root: dir,
    uninstaller: uninstaller ? path.join(dir, uninstaller) : null,
    appUpdateYml: path.join(dir, 'resources', 'app-update.yml'),
    channel: ch,
  }
}

function uninstallWindowsInstall(entry) {
  if (process.platform !== 'win32' || !entry?.root) return { removed: true }
  stopWindowsTree([entry.root])
  let uninstallStatus = 0
  if (entry.uninstaller && fs.existsSync(entry.uninstaller)) {
    const res = runCmd(entry.uninstaller, ['/S'], { allowFailure: true })
    uninstallStatus = res.status ?? -1
  }
  // NSIS silent uninstall runs asynchronously in a temp copy; wait briefly for removal.
  const deadline = Date.now() + 30_000
  while (Date.now() < deadline && fs.existsSync(entry.binary)) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 500)
  }
  let rmError = ''
  try {
    fs.rmSync(entry.root, { recursive: true, force: true })
  } catch (err) {
    rmError = String(err?.message || err)
  }
  let removed = false
  let statError = ''
  try {
    fs.lstatSync(entry.root)
    removed = false
  } catch (err) {
    if (err && err.code === 'ENOENT') {
      removed = true
    } else {
      removed = false
      statError = String(err?.message || err)
    }
  }
  return {
    removed,
    detail: removed
      ? 'removed'
      : `dir not confirmed removed (uninstaller exit=${uninstallStatus}${rmError ? `, rm=${rmError}` : ''}${statError ? `, lstat=${statError}` : ''})`,
  }
}

function refreshMacBundleExecutable(installed) {
  if (platform !== 'macos-arm64' || !installed.bundle) return
  const plist = path.join(installed.bundle, 'Contents', 'Info.plist')
  const res = runCmd('defaults', ['read', plist, 'CFBundleExecutable'], { allowFailure: true })
  if (res.status === 0 && res.stdout.trim()) {
    installed.binary = path.join(installed.bundle, 'Contents', 'MacOS', res.stdout.trim())
  }
}
function readPackageVersionFromAsar(asarPath) {
  if (!fs.existsSync(asarPath)) return null
  const fd = fs.openSync(asarPath, 'r')
  try {
    const prefix = Buffer.alloc(16)
    if (fs.readSync(fd, prefix, 0, 16, 0) < 16) return null
    const headerSize = prefix.readUInt32LE(4)
    const jsonSize = prefix.readUInt32LE(12)
    if (!jsonSize || jsonSize > 32 * 1024 * 1024) return null
    const jsonBuf = Buffer.alloc(jsonSize)
    fs.readSync(fd, jsonBuf, 0, jsonSize, 16)
    const header = JSON.parse(jsonBuf.toString('utf8'))
    const pkgEntry = header?.files?.['package.json']
    if (!pkgEntry || typeof pkgEntry.size !== 'number' || pkgEntry.offset == null) return null
    const dataOffset = 8 + headerSize + Number(pkgEntry.offset)
    const pkgBuf = Buffer.alloc(pkgEntry.size)
    fs.readSync(fd, pkgBuf, 0, pkgEntry.size, dataOffset)
    return JSON.parse(pkgBuf.toString('utf8')).version || null
  } catch {
    return null
  } finally {
    fs.closeSync(fd)
  }
}

function readOnDiskVersion(installed, scratchDir) {
  if (platform === 'macos-arm64' && installed.bundle) {
    const res = runCmd('defaults', ['read', path.join(installed.bundle, 'Contents', 'Info.plist'), 'CFBundleShortVersionString'], { allowFailure: true })
    return res.status === 0 ? res.stdout.trim() : null
  }
  if (platform === 'windows-x64') {
    const res = runCmd(
      'powershell.exe',
      ['-NoProfile', '-Command', '(Get-Item -LiteralPath $env:STIMMA_TEST_EXE).VersionInfo.FileVersion'],
      { env: { ...process.env, STIMMA_TEST_EXE: installed.binary }, allowFailure: true },
    )
    return res.status === 0 ? res.stdout.trim() : null
  }
  // Linux AppImage: electron-updater may replace the AppImage in place OR unlink
  // the old versioned filename and write a new *.AppImage in installed.root.
  const candidates = []
  if (fs.existsSync(installed.binary)) candidates.push(installed.binary)
  if (fs.existsSync(installed.root)) {
    for (const entry of fs.readdirSync(installed.root)) {
      if (!entry.endsWith('.AppImage')) continue
      const full = path.join(installed.root, entry)
      if (!candidates.includes(full)) candidates.push(full)
    }
  }
  let bestVersion = null
  for (const candidate of candidates) {
    const tmp = fs.mkdtempSync(path.join(scratchDir, 'stimma-ver-'))
    try {
      const res = runCmd(candidate, ['--appimage-extract', 'resources/app.asar'], { cwd: tmp, allowFailure: true })
      if (res.status === 0) {
        const ver = readPackageVersionFromAsar(path.join(tmp, 'squashfs-root', 'resources', 'app.asar'))
        if (ver) {
          installed.binary = candidate
          bestVersion = ver
          // Prefer a newly written replacement over the original filename if both exist.
          if (candidate !== candidates[0]) return ver
        }
      }
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true })
    }
  }
  return bestVersion
}

function probeOverrideSeam(installed, scratchDir) {
  if (platform === 'macos-arm64' && installed.bundle) {
    const asar = path.join(installed.bundle, 'Contents', 'Resources', 'app.asar')
    return fs.existsSync(asar) && fs.readFileSync(asar).includes('update-feed-override.txt')
  }
  if (platform === 'windows-x64') {
    const asar = path.join(installed.root, 'resources', 'app.asar')
    return fs.existsSync(asar) && fs.readFileSync(asar).includes('update-feed-override.txt')
  }
  // Linux AppImage: extract resources/app.asar and inspect it.
  const extractDir = path.join(scratchDir, `probe-asar-${Date.now()}`)
  fs.mkdirSync(extractDir, { recursive: true })
  try {
    runCmd(installed.binary, ['--appimage-extract', 'resources/app.asar'], {
      cwd: extractDir,
      allowFailure: true,
    })
    const asar = path.join(extractDir, 'squashfs-root', 'resources', 'app.asar')
    return fs.existsSync(asar) && fs.readFileSync(asar).includes('update-feed-override.txt')
  } finally {
    fs.rmSync(extractDir, { recursive: true, force: true })
  }
}

function listUnixProcessTable() {
  try {
    return execSync('ps -axo pid=,ppid=,args=', { encoding: 'utf8' })
      .trim()
      .split('\n')
      .map((line) => {
        const m = line.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/)
        return m ? { pid: Number(m[1]), ppid: Number(m[2]), args: m[3].trim() } : null
      })
      .filter(Boolean)
  } catch {
    return []
  }
}

function listUnixDescendants(rootPid) {
  const rows = listUnixProcessTable()
  const byParent = new Map()
  for (const row of rows) {
    if (!byParent.has(row.ppid)) byParent.set(row.ppid, [])
    byParent.get(row.ppid).push(row)
  }
  const out = []
  const walk = (pid, depth) => {
    for (const child of byParent.get(pid) || []) {
      out.push({ ...child, depth })
      walk(child.pid, depth + 1)
    }
  }
  walk(rootPid, 1)
  return out
}

function findElectronAppPid(spawnedPid, cdpPort) {
  const desc = listUnixDescendants(spawnedPid)
  // Under xvfb-run + APPIMAGE_EXTRACT_AND_RUN, the launcher wrapper and the
  // real Electron main process both carry --remote-debugging-port=<cdpPort>.
  // Pick the deepest matching non-subprocess (--type=) descendant so we signal
  // Electron main rather than the AppImage extract-and-run wrapper.
  const cdpFlag = `--remote-debugging-port=${cdpPort}`
  const mainCandidates = desc
    .filter((p) => p.args.includes(cdpFlag) && !p.args.includes('--type='))
    .sort((a, b) => b.depth - a.depth)
  if (mainCandidates.length > 0) return mainCandidates[0].pid

  const fallback = desc
    .filter((p) => !/(^|\/)(xvfb|xvfb-run|sh|bash|xauth)(\s|$)/i.test(p.args) && !p.args.includes('--type='))
    .sort((a, b) => b.depth - a.depth)
  return fallback[0]?.pid ?? spawnedPid
}

function unmountUnder(root) {
  if (!platform.startsWith('linux-') || !root) return
  let mountinfo = ''
  try {
    mountinfo = fs.readFileSync('/proc/self/mountinfo', 'utf8')
  } catch {
    return
  }
  const points = mountinfo
    .split('\n')
    .map((line) => line.split(' ')[4])
    .filter((point) => point && point.startsWith(`${root}/`))
    .sort((a, b) => b.length - a.length)
  for (const point of points) {
    const target = point.replace(/\\040/g, ' ')
    for (const [cmd, cmdArgs] of [
      ['fusermount', ['-uz', target]],
      ['umount', ['-l', target]],
    ]) {
      const res = runCmd(cmd, cmdArgs, { allowFailure: true })
      if (res.status === 0) break
    }
  }
}

function isWindowsUpdaterRunning(cacheDirs) {
  if (process.platform !== 'win32') return { ok: true, running: false }
  for (const dirName of cacheDirs) {
    const res = runCmd(
      'powershell.exe',
      [
        '-NoProfile',
        '-Command',
        '$ErrorActionPreference = "Stop"; $p = Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.ExecutablePath -like "$env:LOCALAPPDATA\\$env:STIMMA_TEST_UPDATER_CACHE_DIR\\pending\\*Setup*.exe" }; if($p){"yes"} else {"no"}',
      ],
      {
        env: { ...process.env, STIMMA_TEST_UPDATER_CACHE_DIR: dirName },
        allowFailure: true,
      },
    )
    if (res.status !== 0 || (res.stderr && res.stderr.trim())) {
      return {
        ok: false,
        running: false,
        error: (res.stderr || res.stdout || `exit ${res.status}`).trim(),
      }
    }
    const out = res.stdout.trim()
    if (out === 'yes') return { ok: true, running: true }
    if (out !== 'no') {
      return { ok: false, running: false, error: `unexpected updater check output: ${out}` }
    }
  }
  return { ok: true, running: false }
}

async function stopUnixMatchingPaths(prefixes) {
  const list = (Array.isArray(prefixes) ? prefixes : [prefixes]).filter(Boolean)
  if (process.platform === 'win32' || list.length === 0) return
  const findPids = () => {
    try {
      const lines = execSync('ps -axo pid=,args=', { encoding: 'utf8' }).trim().split('\n')
      const pids = []
      for (const line of lines) {
        const m = line.trim().match(/^(\d+)\s+(.*)$/)
        if (!m) continue
        const pid = Number(m[1])
        if (pid === process.pid) continue
        if (list.some((prefix) => m[2].includes(prefix))) pids.push(pid)
      }
      return pids
    } catch {
      return []
    }
  }
  const initial = findPids()
  for (const pid of initial) {
    try {
      process.kill(pid, 'SIGTERM')
    } catch {
      // gone
    }
  }
  if (initial.length === 0) return
  const deadline = Date.now() + 5_000
  while (Date.now() < deadline && findPids().length > 0) {
    await new Promise((r) => setTimeout(r, 250))
  }
  for (const pid of findPids()) {
    try {
      process.kill(pid, 'SIGKILL')
    } catch {
      // gone
    }
  }
}

function stopWindowsTree(rootDirs) {
  const dirs = (Array.isArray(rootDirs) ? rootDirs : [rootDirs]).filter(Boolean)
  if (dirs.length === 0) return
  runCmd(
    'powershell.exe',
    [
      '-NoProfile',
      '-Command',
      '$roots = ($env:STIMMA_BAKE_ROOTS -split ";") | Where-Object { $_ }; $p = Get-CimInstance Win32_Process | Where-Object { $ep = $_.ExecutablePath; $cl = $_.CommandLine; $roots | Where-Object { ($ep -and $ep.StartsWith($_, [System.StringComparison]::OrdinalIgnoreCase)) -or ($cl -and $cl.IndexOf($_, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) } }; if($p){Stop-Process -Id @($p.ProcessId) -Force -ErrorAction SilentlyContinue}',
    ],
    { env: { ...process.env, STIMMA_BAKE_ROOTS: dirs.join(';') }, allowFailure: true },
  )
}

function listWindowsProcesses(rootDirs, trackedPids = []) {
  const dirs = (Array.isArray(rootDirs) ? rootDirs : [rootDirs]).filter(Boolean)
  const pidsCsv = trackedPids.filter((n) => Number.isInteger(n) && n > 0).join(',')
  const res = runCmd(
    'powershell.exe',
    [
      '-NoProfile',
      '-Command',
      '$ErrorActionPreference = "Stop"; $roots = ($env:STIMMA_BAKE_ROOTS -split ";") | Where-Object { $_ }; $tracked = @(); if ($env:STIMMA_BAKE_PIDS) { $tracked = $env:STIMMA_BAKE_PIDS -split "," | ForEach-Object { [int]$_ } }; $procs = Get-CimInstance Win32_Process -ErrorAction Stop; $matched = $procs | Where-Object { $pidVal = [int]$_.ProcessId; if ($tracked -contains $pidVal) { return $true }; $ep = $_.ExecutablePath; $cl = $_.CommandLine; foreach ($r in $roots) { if (($ep -and $ep.StartsWith($r, [System.StringComparison]::OrdinalIgnoreCase)) -or ($cl -and $cl.IndexOf($r, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) { return $true } }; return $false }; $matched | ForEach-Object { $_.ProcessId }',
    ],
    {
      env: {
        ...process.env,
        STIMMA_BAKE_ROOTS: dirs.join(';'),
        STIMMA_BAKE_PIDS: pidsCsv,
      },
      allowFailure: true,
    },
  )
  if (res.status !== 0 || (res.stderr && res.stderr.trim())) {
    return { ok: false, pids: [], error: (res.stderr || res.stdout || `exit ${res.status}`).trim() }
  }
  const pids = (res.stdout || '')
    .split(/\r?\n/)
    .map((line) => Number.parseInt(line.trim(), 10))
    .filter((n) => Number.isInteger(n) && n > 0 && n !== process.pid)
  return { ok: true, pids: [...new Set(pids)] }
}

async function waitForLog(logPath, needle, child, timeoutMs = 120_000, offset = 0) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (fs.existsSync(logPath)) {
      const content = fs.readFileSync(logPath, 'utf8').slice(offset)
      if (content.includes(needle)) return content
    }
    if (child && child.exitCode !== null) return null
    await new Promise((r) => setTimeout(r, 500))
  }
  return null
}

async function verifyMigratedProfilesAndApi(dataDir, port, stageName) {
  const health = await fetch(`http://127.0.0.1:${port}/`)
  record(stageName, 'backend health endpoint returned 200', health.status === 200 ? 'pass' : 'fail', `HTTP ${health.status}`)

  const profilesRes = await fetch(`http://127.0.0.1:${port}/api/profiles`)
  if (!profilesRes.ok) {
    record(stageName, 'live profiles listed after startup', 'fail', `HTTP ${profilesRes.status}`)
    return
  }
  const profilesBody = await profilesRes.json()
  const profiles = Array.isArray(profilesBody?.profiles) ? profilesBody.profiles : []
  const defaultProfile = profiles.find((p) => p.name === 'Default')
  const secondaryProfile = profiles.find((p) => p.name === 'Bake Secondary')
  const profilesOk = Boolean(defaultProfile && secondaryProfile)
  record(
    stageName,
    'live profiles resolved after startup migration',
    profilesOk ? 'pass' : 'fail',
    `count=${profiles.length} names=${profiles.map((p) => p.name).join(',')}`,
  )
  if (!profilesOk) return

  const liveProfileIds = profiles.map((p) => p.id)
  const script = `
import json, sqlite3
from pathlib import Path
from alembic.script import ScriptDirectory
from utils.migrations import get_alembic_config

data_dir = Path(${JSON.stringify(dataDir)})
for pid in ${JSON.stringify(liveProfileIds)}:
    db_path = str(data_dir / pid / 'stimma_v1.db')
    heads = set(ScriptDirectory.from_config(get_alembic_config(db_path)).get_heads())
    conn = sqlite3.connect(db_path)
    rev = conn.execute('SELECT version_num FROM alembic_version').fetchone()[0]
    p_cnt = conn.execute('SELECT count(*) FROM projects').fetchone()[0]
    c_cnt = conn.execute('SELECT count(*) FROM collections').fetchone()[0]
    m_cnt = conn.execute('SELECT count(*) FROM media_items').fetchone()[0]
    conn.close()
    assert rev in heads, f'{pid}: expected head {heads}, got {rev}'
    assert p_cnt >= 1 and c_cnt >= 1 and m_cnt >= 1, f'{pid}: fixture rows missing'
print('OK')
`
  const res = runCmd(resolvePython(), ['-c', script], {
    cwd: path.join(REPO_ROOT, 'backend'),
    env: { ...process.env, PYTHONPATH: path.join(REPO_ROOT, 'backend') },
    allowFailure: true,
  })
  if (res.status === 0 && res.stdout.includes('OK')) {
    record(stageName, 'SQLite profiles migrated cleanly to Alembic head', 'pass', `${liveProfileIds.length} profiles`)
  } else {
    record(stageName, 'SQLite profiles migrated cleanly to Alembic head', 'fail', (res.stderr || res.stdout || '').slice(-1000))
  }

  const profileHeaders = { 'X-Profile-ID': defaultProfile.id }
  const collectionsRes = await fetch(`http://127.0.0.1:${port}/api/collections`, { headers: profileHeaders })
  const collectionsText = await collectionsRes.text()
  const hasSeeded = collectionsRes.ok && collectionsText.includes('Bake Collection (default)')
  record(
    stageName,
    'migrated fixture collection readable via API',
    hasSeeded ? 'pass' : 'fail',
    `HTTP ${collectionsRes.status}`,
  )

  const writeRes = await fetch(`http://127.0.0.1:${port}/api/collections`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...profileHeaders },
    body: JSON.stringify({ name: 'Bake Post-Migration Write Check' }),
  })
  record(
    stageName,
    'backend database accepts writes after migration',
    writeRes.ok ? 'pass' : 'fail',
    `HTTP ${writeRes.status}`,
  )
}

function loadPlaywrightChromium() {
  const req = createRequire(path.join(REPO_ROOT, 'frontend', 'package.json'))
  return req('playwright').chromium
}

async function connectCdp(cdpPort, timeoutMs = 45_000) {
  const chromium = loadPlaywrightChromium()
  const deadline = Date.now() + timeoutMs
  let browser = null
  while (Date.now() < deadline && !browser) {
    try {
      browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`)
    } catch {
      await new Promise((r) => setTimeout(r, 500))
    }
  }
  if (!browser) throw new Error(`DevTools endpoint on port ${cdpPort} did not accept connection`)
  const page = browser
    .contexts()
    .flatMap((ctx) => ctx.pages())
    .find((p) => p.url().startsWith('app://stimma'))
  if (!page) {
    await browser.close().catch(() => {})
    throw new Error('Stimma renderer window not found via CDP')
  }
  await page.waitForFunction(() => window.stimmaDesktop?.kind === 'electron', { timeout: 30_000 })
  return { browser, page }
}

async function runUiCdpSmoke(cdpPort, expectedVer, stageName) {
  let browser
  try {
    const conn = await connectCdp(cdpPort)
    browser = conn.browser
    const page = conn.page
    const pageErrors = []
    page.on('pageerror', (e) => pageErrors.push(e.message))
    const appVersion = await page.evaluate(() => window.stimmaDesktop.getAppVersion())
    await page
      .waitForFunction(() => Boolean(document.body && document.body.innerText.trim().length > 0), undefined, {
        timeout: 15_000,
      })
      .catch(() => {})
    const bodyLen = await page.evaluate(() => document.body.innerText.trim().length)
    const verOk = !expectedVer || appVersion === expectedVer
    record(
      stageName,
      'packaged renderer UI mounted via CDP',
      verOk && bodyLen > 0 && pageErrors.length === 0 ? 'pass' : 'fail',
      `version=${appVersion} expected=${expectedVer || 'any'} textLen=${bodyLen} errors=${pageErrors.length}`,
    )
    return { appVersion }
  } catch (err) {
    record(stageName, 'packaged renderer UI mounted via CDP', 'fail', String(err?.message || err))
    return { appVersion: null }
  } finally {
    await browser?.close().catch(() => {})
  }
}

function listRepoReleaseTags() {
  const tags = new Set()
  const local = runCmd('git', ['tag', '--list', 'v*'], { cwd: REPO_ROOT, allowFailure: true })
  if (local.status === 0) {
    for (const line of local.stdout.split(/\r?\n/)) {
      const t = line.trim()
      if (t) tags.add(t)
    }
  }
  const remote = runCmd('git', ['ls-remote', '--tags', '--refs', 'origin', 'refs/tags/v*'], {
    cwd: REPO_ROOT,
    allowFailure: true,
  })
  if (remote.status === 0) {
    for (const line of remote.stdout.split(/\r?\n/)) {
      const m = /\brefs\/tags\/(v\S+)$/.exec(line.trim())
      if (m) tags.add(m[1])
    }
  }
  return [...tags]
}

function isMacShipItRunning(bundleId) {
  if (platform !== 'macos-arm64' || !bundleId) return false
  const res = runCmd('ps', ['-axo', 'args='], { allowFailure: true })
  // Fail closed: if process inspection fails, assume ShipIt may still be active
  // rather than proceeding with cleanup or scratch deletion.
  if (res.status !== 0) return true
  const needle = `${bundleId}.ShipIt`
  return res.stdout.split(/\r?\n/).some((line) => line.includes('ShipIt') && line.includes(needle))
}

async function waitForMacShipItIdle(bundleId, timeoutMs = 30_000) {
  if (platform !== 'macos-arm64' || !bundleId) return true
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (!isMacShipItRunning(bundleId)) return true
    await new Promise((r) => setTimeout(r, 500))
  }
  return false
}

function attachOutputCapture(child) {
  const cap = { stdout: '', stderr: '' }
  const append = (key, chunk) => {
    cap[key] = (cap[key] + String(chunk)).slice(-8192)
  }
  child.stdout?.on('data', (chunk) => append('stdout', chunk))
  child.stderr?.on('data', (chunk) => append('stderr', chunk))
  child._bakeOutput = cap
  return child
}

function launchPackaged(binary, dataDir, cacheDir, homeDir, sandboxName, cdpPort) {
  const env = { ...process.env }
  delete env.ELECTRON_RUN_AS_NODE
  delete env.STIMMA_DEV
  delete env.WAYLAND_DISPLAY
  env.STIMMA_SANDBOX = sandboxName
  env.STIMMA_DATA_DIR = dataDir
  env.STIMMA_CACHE_DIR = cacheDir

  const appArgs = [`--remote-debugging-port=${cdpPort}`]
  if (platform === 'macos-arm64') {
    // Isolate ~/Library/Caches so electron-updater never touches the runner's real home cache.
    env.HOME = homeDir
    fs.mkdirSync(path.join(homeDir, 'Library', 'Caches'), { recursive: true })
    return attachOutputCapture(spawn(binary, appArgs, { env, stdio: ['ignore', 'pipe', 'pipe'] }))
  }
  if (platform.startsWith('linux-')) {
    // Isolate OS user cache (electron-updater writes pending updates under XDG_CACHE_HOME).
    env.HOME = homeDir
    env.XDG_CACHE_HOME = path.join(homeDir, '.cache')
    env.XDG_DATA_HOME = path.join(homeDir, '.local', 'share')
    env.XDG_CONFIG_HOME = path.join(homeDir, '.config')
    fs.mkdirSync(env.XDG_CACHE_HOME, { recursive: true })
    fs.mkdirSync(env.XDG_DATA_HOME, { recursive: true })
    fs.mkdirSync(env.XDG_CONFIG_HOME, { recursive: true })
    const linuxTmp = path.join(path.dirname(dataDir), 't')
    fs.mkdirSync(linuxTmp, { recursive: true })
    env.APPIMAGE_EXTRACT_AND_RUN = '1'
    env.ELECTRON_OZONE_PLATFORM_HINT = 'x11'
    env.TMPDIR = linuxTmp
    // Reuse an outer xvfb-run DISPLAY when provided (avoid nested xvfb-run).
    if (process.env.DISPLAY) {
      return attachOutputCapture(spawn(binary, appArgs, { env, stdio: ['ignore', 'pipe', 'pipe'] }))
    }
    return attachOutputCapture(spawn('xvfb-run', ['-a', binary, ...appArgs], { env, stdio: ['ignore', 'pipe', 'pipe'] }))
  }
  return attachOutputCapture(spawn(binary, appArgs, { env, stdio: ['ignore', 'pipe', 'pipe'] }))
}

async function gracefulQuit(child, installed, cdpPort, dataDir = '') {
  let trackedPids = []
  if (process.platform === 'win32') {
    const runtimeDir = dataDir ? path.join(path.dirname(dataDir), '.python-runtime') : ''
    const matchRoots = [installed.root, runtimeDir, dataDir].filter(Boolean)
    const beforeSnap = listWindowsProcesses(matchRoots, child.pid ? [child.pid] : [])
    const prePids = beforeSnap.ok ? beforeSnap.pids : child.pid ? [child.pid] : []

    // Closing the final window on Windows hides to tray instead of quitting.
    // Request clean browser shutdown via CDP Browser.close (triggers before-quit),
    // falling back to ending only the Electron main process so the watchdog's
    // parent-death monitoring is still proved to reap the Python backend.
    try {
      const conn = await connectCdp(cdpPort, 5000)
      const cdpSession = await conn.browser.newBrowserCDPSession()
      await cdpSession.send('Browser.close').catch(() => {})
      await conn.browser.close().catch(() => {})
    } catch {
      // CDP unavailable; fall through
    }
    await new Promise((resolve) => {
      if (child.exitCode !== null) return resolve()
      child.once('exit', resolve)
      setTimeout(resolve, 8_000)
    })
    if (child.exitCode === null) {
      try {
        child.kill()
      } catch {
        // already exited
      }
      await new Promise((resolve) => {
        if (child.exitCode !== null) return resolve()
        child.once('exit', resolve)
        setTimeout(resolve, 6_000)
      })
    }
    await new Promise((r) => setTimeout(r, 5000))
    const afterSnap = listWindowsProcesses(matchRoots, prePids)
    if (!beforeSnap.ok || !afterSnap.ok) {
      stopWindowsTree(matchRoots)
      return {
        clean: false,
        detail: `Windows process enumeration failed: ${beforeSnap.error || afterSnap.error}`,
      }
    }
    if (afterSnap.pids.length > 0) {
      stopWindowsTree(matchRoots)
      return { clean: false, detail: `survivors=${afterSnap.pids.join(',')}` }
    }
    return { clean: true, detail: `survivors=0 (tracked=${prePids.length})` }
  }

  const appPid = platform.startsWith('linux-') ? findElectronAppPid(child.pid, cdpPort) : child.pid
  trackedPids = [appPid, ...listUnixDescendants(appPid).map((p) => p.pid)]
  try {
    process.kill(appPid, 'SIGTERM')
  } catch {
    // already exited
  }
  await new Promise((resolve) => {
    if (child.exitCode !== null) return resolve()
    child.once('exit', resolve)
    setTimeout(resolve, 12_000)
  })
  await new Promise((r) => setTimeout(r, 4000))
  const survivors = trackedPids.filter((pid) => {
    try {
      process.kill(pid, 0)
      return true
    } catch {
      return false
    }
  })
  for (const pid of survivors) {
    try {
      process.kill(pid, 'SIGKILL')
    } catch {
      // gone
    }
  }
  return survivors.length === 0
    ? { clean: true, detail: 'survivors=none' }
    : { clean: false, detail: `survivors=${survivors.join(',')}` }
}

scratch = makeScratchRoot()
const installedEntries = []

try {
  // 1. Download candidate artifact from R2 download.json.
  const dlUrl = `${baseUrl.replace(/\/$/, '')}/stimma/${channel}/${spec.feedTarget}/download.json`
  const dlMeta = await fetchJson(dlUrl)
  if (expectedVersion && dlMeta.version !== expectedVersion) {
    record('install', 'download.json matches expected version', 'fail', `feed=${dlMeta.version} expected=${expectedVersion}`)
  } else {
    record('install', 'candidate download.json resolved', 'pass', `version=${dlMeta.version}`)
  }

  const artifactPath = path.join(scratch, dlMeta.filename)
  const size = await downloadFile(dlMeta.url, artifactPath)
  record('install', 'candidate installer downloaded', size > 0 ? 'pass' : 'fail', `${dlMeta.filename} (${size} bytes)`)

  const installDir = path.join(scratch, 'candidate-app')
  const installed = installArtifact(artifactPath, installDir, channel)
  installedEntries.push(installed)
  record('install', 'candidate artifact installed cleanly', 'pass', path.basename(installed.binary))

  if (platform === 'macos-arm64' && installed.bundle) {
    const sig = runCmd('codesign', ['--verify', '--deep', '--strict', installed.bundle], { allowFailure: true })
    record('install', 'macOS code signature verified', sig.status === 0 ? 'pass' : 'fail', (sig.stderr || 'ok').trim())
  }

  // 2. Stage: channels — verify per-channel updater cache isolation.
  if (stages.has('channels')) {
    const expectedCache = expectedCacheDirName(channel)
    let actualCache = installed.appUpdateYml ? readCacheDirFromYml(installed.appUpdateYml) : null
    if (!actualCache && platform.startsWith('linux-')) {
      const extractDir = path.join(scratch, 'extract-meta')
      fs.mkdirSync(extractDir, { recursive: true })
      runCmd(installed.binary, ['--appimage-extract', 'resources/app-update.yml'], {
        cwd: extractDir,
        allowFailure: true,
      })
      actualCache = readCacheDirFromYml(path.join(extractDir, 'squashfs-root', 'resources', 'app-update.yml'))
    }
    if (actualCache) {
      record(
        'channels',
        'updater cache directory is isolated per channel',
        actualCache === expectedCache ? 'pass' : 'fail',
        `actual=${actualCache} expected=${expectedCache}`,
      )
    } else {
      record('channels', 'updater cache directory metadata readable', 'fail', 'app-update.yml missing updaterCacheDirName')
    }
  }

  // 3. Stage: install + migrate + smoke against real populated old-schema fixture.
  if (stages.has('install') || stages.has('migrate') || stages.has('smoke')) {
    const dataDir = path.join(scratch, 'data')
    const cacheDir = path.join(scratch, 'cache')
    const homeDir = path.join(scratch, 'home')
    fs.mkdirSync(cacheDir, { recursive: true })
    fs.mkdirSync(homeDir, { recursive: true })
    runCmd(resolvePython(), [path.join(REPO_ROOT, 'bake', 'fixtures', 'build_old_profile.py'), '--data-dir', dataDir])

    const cdpPort = await getFreePort()
    const shellLog = path.join(dataDir, 'Logs', 'Stimma-shell.log')
    const child = launchPackaged(installed.binary, dataDir, cacheDir, homeDir, runId, cdpPort)

    try {
      const portLog = await waitForLog(shellLog, 'Detected port:', child, 120_000)
      if (!portLog) {
        record('install', 'packaged app booted backend', 'fail', formatChildDiagnostics(child, shellLog))
      } else {
        const port = Number(portLog.match(/Detected port: (\d+)/)?.[1] || '0')
        record('install', 'packaged app booted backend', port > 0 ? 'pass' : 'fail', `port=${port}`)

        const healthLog = await waitForLog(shellLog, 'Health check response: 200', child, 120_000)
        record('install', 'renderer health check returned 200', healthLog ? 'pass' : 'fail')

        const logNow = fs.readFileSync(shellLog, 'utf8')
        const hasMigError = /Bad file descriptor|Cannot safely migrate|Migration failed/i.test(logNow)
        record('migrate', 'zero migration errors in shell log', hasMigError ? 'fail' : 'pass')

        if (port > 0) {
          await verifyMigratedProfilesAndApi(dataDir, port, 'migrate')
        }
        if (stages.has('smoke')) {
          await runUiCdpSmoke(cdpPort, dlMeta.version, 'smoke')
        }
      }
    } finally {
      const quit = await gracefulQuit(child, installed, cdpPort, dataDir)
      record('install', 'clean quit leaves no orphan processes', quit.clean ? 'pass' : 'fail', quit.detail)
    }
  }

  // 4. Stage: update (real prior release -> candidate with full post-update startup & version proof).
  // Fails closed if baseline is unavailable, identical, or lacks the sandbox override seam
  // (explicitly waivable in bake/known-issues.json during a first transitional release).
  if (stages.has('update')) {
    // On Windows, NSIS installs each channel to %LOCALAPPDATA%\<ProductName>.
    // Remove Stage 1's candidate install BEFORE testing the upgrade so a
    // cross-channel upgrade (e.g. production -> beta) cannot falsely match a
    // pre-existing candidate install in %LOCALAPPDATA%\Stimma Beta.
    let preUpgradeReady = true
    if (process.platform === 'win32') {
      const cleared = uninstallWindowsInstall(installed)
      if (!cleared.removed) {
        record(
          'update',
          'clear Stage 1 candidate install before upgrade',
          'fail',
          cleared.detail,
        )
        preUpgradeReady = false
      }
    }

    let priorMeta = null
    let effectiveFromChannel = fromChannel
    let baselineNote = ''
    if (preUpgradeReady) {
      if (platform === 'macos-arm64') {
        // Squirrel.Mac locates and verifies updates by matching the running app's
        // CFBundleIdentifier and codesign designated requirement, which differ per
        // channel (ai.stimma.stimma vs .beta vs .canary). Always exercise a real
        // same-channel prior -> candidate upgrade on macOS.
        effectiveFromChannel = channel
        try {
          priorMeta = await resolveMacSameChannelBaseline({
            channel,
            candidateMeta: dlMeta,
            baseUrl,
            listGitTags: listRepoReleaseTags,
          })
          if (!priorMeta) {
            record(
              'update',
              `resolve ${channel} same-channel macOS baseline installer`,
              'fail',
              `no reachable strictly-older ${channel} macOS DMG found before ${dlMeta.version}`,
            )
          } else {
            baselineNote =
              fromChannel !== channel
                ? `same-channel macOS baseline (${priorMeta.source}; requested from_channel=${fromChannel})`
                : `same-channel macOS baseline (${priorMeta.source})`
          }
        } catch (err) {
          record('update', `resolve ${channel} same-channel macOS baseline installer`, 'fail', String(err?.message || err))
        }
      } else {
        try {
          priorMeta = await fetchJson(`${baseUrl.replace(/\/$/, '')}/stimma/${fromChannel}/${spec.feedTarget}/download.json`)
        } catch (err) {
          record('update', `resolve ${fromChannel} baseline installer`, 'fail', String(err?.message || err))
        }
      }
    }

    if (priorMeta && priorMeta.version === dlMeta.version) {
      record('update', `${effectiveFromChannel} -> ${channel} upgrade`, 'fail', `baseline and candidate have same version (${dlMeta.version})`)
    } else if (priorMeta) {
      const priorPath = path.join(scratch, `prior-${priorMeta.filename}`)
      await downloadFile(priorMeta.url, priorPath)
      const priorDir = path.join(scratch, 'prior-app')
      const priorInstalled = installArtifact(priorPath, priorDir, effectiveFromChannel)
      installedEntries.push(priorInstalled)

      const needsOverride = effectiveFromChannel !== channel
      const supportsOverride = !needsOverride || probeOverrideSeam(priorInstalled, scratch)

      if (needsOverride && !supportsOverride) {
        record(
          'update',
          'cross-channel upgrade requires update-feed-override.txt seam',
          'fail',
          `prior release ${priorMeta.version} (${effectiveFromChannel}) predates update-feed-override.txt seam`,
        )
      } else {
        const updDataDir = path.join(scratch, 'upd-data')
        const updCacheDir = path.join(scratch, 'upd-cache')
        const updHomeDir = path.join(scratch, 'upd-home')
        fs.mkdirSync(updCacheDir, { recursive: true })
        fs.mkdirSync(updHomeDir, { recursive: true })
        runCmd(resolvePython(), [path.join(REPO_ROOT, 'bake', 'fixtures', 'build_old_profile.py'), '--data-dir', updDataDir])
        if (needsOverride) {
          fs.writeFileSync(path.join(updDataDir, 'update-feed-override.txt'), `${channel}\n`)
        }

        // Seed a sentinel file in a peer channel distinct from BOTH effectiveFromChannel and channel.
        const peerChannel =
          ['production', 'beta', 'canary'].find((c) => c !== effectiveFromChannel && c !== channel) || 'debug'
        const osCacheBase = platform.startsWith('linux-')
          ? path.join(updHomeDir, '.cache')
          : process.platform === 'win32'
            ? process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local')
            : path.join(updHomeDir, 'Library', 'Caches')
        const peerPendingDir = path.join(osCacheBase, expectedCacheDirName(peerChannel), 'pending')
        fs.mkdirSync(peerPendingDir, { recursive: true })
        const sentinelToken = `untouched-${runId}\n`
        const peerSentinel = path.join(peerPendingDir, `bake-sentinel-${runId}.txt`)
        fs.writeFileSync(peerSentinel, sentinelToken)

        // Snapshot macOS ShipIt logs before launch so diagnostics only include this run.
        // Foundation's NSCachesDirectory uses getpwuid (real home) rather than $HOME.
        activeMacShipItBundleId = platform === 'macos-arm64' ? priorInstalled.bundleId : null
        const shipItOffsets =
          platform === 'macos-arm64'
            ? snapshotMacShipItOffsets(priorInstalled.bundleId, [os.homedir(), updHomeDir])
            : null

        const updPort = await getFreePort()
        const updLog = path.join(updDataDir, 'Logs', 'Stimma-shell.log')
        const child = launchPackaged(priorInstalled.binary, updDataDir, updCacheDir, updHomeDir, `${runId}-upd`, updPort)
        let relaunchedChild = null
        let postCdpPort = null
        let targetInstalled = priorInstalled
        let browser
        try {
          const readyLog = await waitForLog(updLog, 'Health check response: 200', child, 120_000)
          if (!readyLog) {
            throw new Error('Prior release failed to boot before update')
          }

          const conn = await connectCdp(updPort)
          browser = conn.browser
          const page = conn.page
          const beforeVer = await page.evaluate(() => window.stimmaDesktop.getAppVersion())
          if (beforeVer !== priorMeta.version) {
            throw new Error(`Prior app reported ${beforeVer}, expected ${priorMeta.version}`)
          }

          const pill = page.locator('[data-update-controls] button').first()
          const pillVisible = await pill.isVisible().catch(() => false)
          const pillLabel = pillVisible
            ? ((await pill.getAttribute('aria-label').catch(() => '')) ||
                (await pill.innerText().catch(() => '')) ||
                '').trim()
            : ''
          // Clicking the pill while it shows "Updating …" only opens Settings
          // instead of triggering download/relaunch; only click when actionable.
          const pillActionable = pillVisible && /^Update\b/i.test(pillLabel) && !pillLabel.includes('…')
          if (pillActionable) {
            await pill.click()
          } else {
            const found = await page.evaluate(async () => {
              const u = await window.stimmaDesktop.checkForUpdate()
              if (!u) return null
              const ver = u.version
              await u.download()
              await u.install()
              await u.close()
              return ver
            })
            if (found !== dlMeta.version) {
              throw new Error(`Expected update ${dlMeta.version}, updater offered ${found}`)
            }
            await page.evaluate(() => window.stimmaDesktop.relaunch()).catch(() => {})
          }
          await browser.close().catch(() => {})
          browser = null

          // Wait for on-disk binary to update to candidate version.
          // On Windows, NSIS installs into %LOCALAPPDATA%\<candidate ProductName>,
          // which differs from priorInstalled.root on cross-channel hops (e.g. production -> beta).
          const windowsTargetDir =
            process.platform === 'win32'
              ? path.join(
                  process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'),
                  productNameForChannel(channel),
                )
              : null
          const swapDeadline = Date.now() + 180_000
          let onDiskVer = null
          while (Date.now() < swapDeadline) {
            if (windowsTargetDir) {
              const candidateInstall = findWindowsInstallInDir(windowsTargetDir, channel)
              if (candidateInstall) {
                onDiskVer = readOnDiskVersion(candidateInstall, scratch)
                if (onDiskVer === dlMeta.version) {
                  targetInstalled = candidateInstall
                  installedEntries.push(candidateInstall)
                  break
                }
              }
            } else {
              onDiskVer = readOnDiskVersion(priorInstalled, scratch)
              if (onDiskVer === dlMeta.version) break
            }
            await new Promise((r) => setTimeout(r, 2000))
          }
          if (onDiskVer !== dlMeta.version) {
            throw new Error(`On-disk version after update is ${onDiskVer}, expected ${dlMeta.version}`)
          }
          record('update', `on-disk binary replaced (${priorMeta.version} -> ${dlMeta.version})`, 'pass', baselineNote)

          // On macOS, wait for ShipIt to finish post-swap launch/cleanup and refresh CFBundleExecutable.
          if (platform === 'macos-arm64') {
            const shipItIdle = await waitForMacShipItIdle(priorInstalled.bundleId)
            if (!shipItIdle) {
              preserveScratch = true
              throw new Error(`macOS ShipIt (${priorInstalled.bundleId}.ShipIt) did not exit before timeout`)
            }
            refreshMacBundleExecutable(targetInstalled)
          }

          // On Windows, NSIS replaces the main EXE before finishing portable backend
          // extraction; wait for the pending installer process to exit before relaunching.
          if (process.platform === 'win32') {
            const cacheDirs = [...new Set([expectedCacheDirName(effectiveFromChannel), expectedCacheDirName(channel)])]
            const extractDeadline = Date.now() + 180_000
            let updaterState = isWindowsUpdaterRunning(cacheDirs)
            while (Date.now() < extractDeadline && updaterState.ok && updaterState.running) {
              await new Promise((r) => setTimeout(r, 1000))
              updaterState = isWindowsUpdaterRunning(cacheDirs)
            }
            if (!updaterState.ok) {
              throw new Error(`Windows updater process check failed: ${updaterState.error}`)
            }
            if (updaterState.running) {
              throw new Error('NSIS updater installer did not finish extraction before timeout')
            }
          }

          // Confirm peer channel updater cache sentinel survived with intact contents.
          const peerIntact = fs.existsSync(peerSentinel) && fs.readFileSync(peerSentinel, 'utf8') === sentinelToken
          record('update', `peer channel (${peerChannel}) updater cache remained intact`, peerIntact ? 'pass' : 'fail')

          // Stop any auto-relaunched instance (even outside original process tree) before launching cleanly.
          await gracefulQuit(child, priorInstalled, updPort, updDataDir)
          if (process.platform === 'win32') {
            stopWindowsTree([
              priorInstalled.root,
              targetInstalled.root,
              path.join(path.dirname(updDataDir), '.python-runtime'),
              updDataDir,
            ])
          } else {
            await stopUnixMatchingPaths([
              targetInstalled.bundle || targetInstalled.root,
              path.join(path.dirname(updDataDir), 't'),
              updDataDir,
            ])
          }
          await new Promise((r) => setTimeout(r, 2000))

          const postOffset = fs.existsSync(updLog) ? fs.readFileSync(updLog, 'utf8').length : 0
          postCdpPort = await getFreePort()
          relaunchedChild = launchPackaged(targetInstalled.binary, updDataDir, updCacheDir, updHomeDir, `${runId}-upd`, postCdpPort)

          const postPortLog = await waitForLog(updLog, 'Detected port:', relaunchedChild, 120_000, postOffset)
          if (!postPortLog) {
            throw new Error('Updated candidate failed to start backend after relaunch')
          }
          const postBackendPort = Number(postPortLog.match(/Detected port: (\d+)/)?.[1] || '0')
          const postHealthLog = await waitForLog(updLog, 'Health check response: 200', relaunchedChild, 120_000, postOffset)
          if (!postHealthLog) {
            throw new Error('Updated candidate renderer health check did not return 200')
          }

          await runUiCdpSmoke(postCdpPort, dlMeta.version, 'update')
          if (postBackendPort > 0) {
            await verifyMigratedProfilesAndApi(updDataDir, postBackendPort, 'update')
          }
        } catch (err) {
          const baseMessage = String(err?.message || err)
          let diag = ''
          try {
            const shipItLog = shipItOffsets ? readMacShipItDiagnostics(shipItOffsets) : ''
            diag = formatChildDiagnostics(relaunchedChild || child, updLog, { shipItLog })
          } catch {
            // Preserve the original failure message if diagnostic capture throws.
          }
          record(
            'update',
            `upgrade ${priorMeta.version} -> ${dlMeta.version}`,
            'fail',
            diag ? `${baseMessage}\n${diag}` : baseMessage,
          )
        } finally {
          await browser?.close().catch(() => {})
          if (relaunchedChild) {
            await gracefulQuit(relaunchedChild, targetInstalled, postCdpPort || updPort, updDataDir)
          } else {
            await gracefulQuit(child, priorInstalled, updPort, updDataDir)
          }
          fs.rmSync(peerSentinel, { force: true })
        }
      }
    }
  }
} catch (err) {
  record('install', 'desktop bake aborted', 'fail', String(err?.message || err))
} finally {
  if (process.platform === 'win32') {
    const seenRoots = new Set()
    for (const entry of installedEntries) {
      if (!entry?.root || seenRoots.has(entry.root)) continue
      seenRoots.add(entry.root)
      uninstallWindowsInstall(entry)
    }
  }
  unmountUnder(scratch)
  if (!preserveScratch && !isMacShipItRunning(activeMacShipItBundleId)) {
    try {
      fs.rmSync(scratch, { recursive: true, force: true })
    } catch {
      // never let cleanup suppress results.json output
    }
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
