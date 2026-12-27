/**
 * Child-process and macOS Squirrel/ShipIt diagnostic helpers for desktop bake failures.
 */

import fs from 'node:fs'
import path from 'node:path'

/**
 * Record current byte offsets of macOS ShipIt stderr logs before an update
 * attempt so failure diagnostics only surface lines emitted by this run.
 */
export function snapshotMacShipItOffsets(bundleId, homeDirs = []) {
  const offsets = new Map()
  if (!bundleId) return offsets
  const seen = new Set()
  for (const home of homeDirs) {
    if (!home || seen.has(home)) continue
    seen.add(home)
    const logPath = path.join(home, 'Library', 'Caches', `${bundleId}.ShipIt`, 'ShipIt_stderr.log')
    let size = 0
    try {
      size = fs.statSync(logPath).size
    } catch {
      size = 0
    }
    offsets.set(logPath, size)
  }
  return offsets
}

/**
 * Read bytes appended to any snapshotted ShipIt_stderr.log since the snapshot.
 */
export function readMacShipItDiagnostics(offsets, maxChars = 2000) {
  if (!offsets || offsets.size === 0) return ''
  const chunks = []
  for (const [logPath, startOffset] of offsets.entries()) {
    if (!fs.existsSync(logPath)) continue
    let size = 0
    try {
      size = fs.statSync(logPath).size
    } catch {
      continue
    }
    if (size === 0) continue
    const offset = size >= startOffset ? startOffset : 0
    if (size <= offset) continue
    const fd = fs.openSync(logPath, 'r')
    try {
      const len = size - offset
      const buf = Buffer.alloc(len)
      fs.readSync(fd, buf, 0, len, offset)
      const text = buf.toString('utf8').trim()
      if (text) chunks.push(text)
    } finally {
      fs.closeSync(fd)
    }
  }
  const combined = chunks.join('\n').trim()
  return combined.length > maxChars ? combined.slice(-maxChars) : combined
}

/**
 * Format compact, self-explanatory diagnostics from Stimma-shell.log,
 * [updater] log lines, optional macOS ShipIt logs, and child stdout/stderr.
 */
export function formatChildDiagnostics(child, shellLogPath, options = {}) {
  const parts = []
  if (shellLogPath && fs.existsSync(shellLogPath)) {
    const full = fs.readFileSync(shellLogPath, 'utf8')
    const tail = full.slice(-1500).trim()
    if (tail) parts.push(`shellLog:\n${tail}`)
    // Late backend/proxy chatter during a long swap wait can push [updater]
    // errors out of the tail window; include them explicitly when missed.
    const updaterLines = full
      .split(/\r?\n/)
      .filter((line) => /\[updater\]/i.test(line))
      .slice(-20)
    if (updaterLines.some((line) => !tail.includes(line))) {
      parts.push(`updaterLog:\n${updaterLines.join('\n')}`)
    }
  } else {
    parts.push('(no shell log)')
  }
  const shipItLog = String(options.shipItLog || '').trim()
  if (shipItLog) {
    parts.push(`shipItLog:\n${shipItLog.slice(-2000)}`)
  }
  if (child?.exitCode !== null && child?.exitCode !== undefined) {
    parts.push(`exitCode=${child.exitCode}`)
  }
  const stderr = child?._bakeOutput?.stderr?.trim()
  const stdout = child?._bakeOutput?.stdout?.trim()
  if (stderr) parts.push(`stderr:\n${stderr.slice(-1500)}`)
  if (stdout) parts.push(`stdout:\n${stdout.slice(-1000)}`)
  return parts.join('\n')
}
