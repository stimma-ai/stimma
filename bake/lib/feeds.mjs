/**
 * Published R2 feed resolution and integrity checks for Stimma desktop and
 * headless release channels.
 */

import crypto from 'node:crypto'

export const DEFAULT_UPDATE_BASE_URL = 'https://updates.stimma.ai'

// SPKI DER prefix for raw 32-byte Ed25519 public keys (RFC 8410).
const ED25519_SPKI_PREFIX = Buffer.from('302a300506032b6570032100', 'hex')

/**
 * Pure-Node verification of a minisign-signed headless latest.json envelope
 * ({ payload: base64, signature: base64 }) against a minisign public key file.
 * Supports both legacy ("Ed") and BLAKE2b-512 prehashed ("ED") signatures.
 */
export function verifyMinisignEnvelope(envelope, publicKeyText) {
  if (!envelope?.payload || !envelope?.signature) {
    throw new Error('Signed headless envelope missing payload or signature')
  }
  const pubLines = String(publicKeyText)
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
  if (pubLines.length < 2) {
    throw new Error('Invalid minisign public key format')
  }
  const pubRaw = Buffer.from(pubLines[1], 'base64')
  if (pubRaw.length !== 42 || pubRaw.subarray(0, 2).toString('ascii') !== 'Ed') {
    throw new Error('Unsupported or malformed minisign public key')
  }
  const pubKeyId = pubRaw.subarray(2, 10)
  const rawEd25519 = pubRaw.subarray(10, 42)
  const keyObject = crypto.createPublicKey({
    key: Buffer.concat([ED25519_SPKI_PREFIX, rawEd25519]),
    format: 'der',
    type: 'spki',
  })

  const payloadBytes = Buffer.from(envelope.payload, 'base64')
  const sigText = Buffer.from(envelope.signature, 'base64').toString('utf8')
  const sigLines = sigText
    .split(/\r?\n/)
    .map((l) => l.replace(/\r$/, ''))
    .filter((l) => l.length > 0)
  if (sigLines.length < 4 || !sigLines[2].startsWith('trusted comment: ')) {
    throw new Error('Malformed minisign signature block')
  }

  const sigRaw = Buffer.from(sigLines[1], 'base64')
  if (sigRaw.length !== 74) {
    throw new Error(`Unexpected minisign signature length: ${sigRaw.length}`)
  }
  const sigAlg = sigRaw.subarray(0, 2).toString('ascii')
  if (sigAlg !== 'Ed' && sigAlg !== 'ED') {
    throw new Error(`Unsupported minisign signature algorithm: ${sigAlg}`)
  }
  const sigKeyId = sigRaw.subarray(2, 10)
  if (!sigKeyId.equals(pubKeyId)) {
    throw new Error('Minisign key ID mismatch')
  }
  const primarySig = sigRaw.subarray(10, 74)
  const dataToVerify =
    sigAlg === 'ED' ? crypto.createHash('blake2b512').update(payloadBytes).digest() : payloadBytes
  if (!crypto.verify(null, dataToVerify, keyObject, primarySig)) {
    throw new Error('Minisign payload signature invalid')
  }

  const trustedComment = sigLines[2].slice('trusted comment: '.length)
  const globalSig = Buffer.from(sigLines[3], 'base64')
  if (globalSig.length !== 64) {
    throw new Error('Malformed minisign global signature')
  }
  const globalData = Buffer.concat([primarySig, Buffer.from(trustedComment, 'utf8')])
  if (!crypto.verify(null, globalData, keyObject, globalSig)) {
    throw new Error('Minisign trusted-comment global signature invalid')
  }
  return true
}

export const TARGET_SPEC = {
  'linux-x64': {
    kind: 'desktop',
    feedTarget: 'linux-x86_64',
    electronManifest: 'latest-linux.yml',
    requiresBlockmap: false,
  },
  'linux-arm64': {
    kind: 'desktop',
    feedTarget: 'linux-aarch64',
    electronManifest: 'latest-linux-arm64.yml',
    requiresBlockmap: false,
  },
  'windows-x64': {
    kind: 'desktop',
    feedTarget: 'windows-x86_64',
    electronManifest: 'latest.yml',
    requiresBlockmap: true,
  },
  'macos-arm64': {
    kind: 'desktop',
    feedTarget: 'darwin-aarch64',
    electronManifest: 'latest-mac.yml',
    // macOS publishes .dmg.blockmap today; warn if .zip.blockmap is missing.
    requiresBlockmap: false,
    warnMissingBlockmap: true,
  },
  'headless-amd64': {
    kind: 'headless',
    feedTarget: 'headless-linux-x86_64',
  },
  'headless-arm64': {
    kind: 'headless',
    feedTarget: 'headless-linux-aarch64',
  },
}

/**
 * Minimal parser for electron-builder's flat latest*.yml files (avoids external YAML deps).
 */
export function parseElectronYaml(text) {
  let version = null
  let primaryPath = null
  const fileUrls = []
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#')) continue
    if (line.startsWith('version:')) {
      version = line.slice('version:'.length).trim().replace(/^['"]|['"]$/g, '')
    } else if (line.startsWith('path:')) {
      primaryPath = line.slice('path:'.length).trim().replace(/^['"]|['"]$/g, '')
    } else if (line.startsWith('- url:')) {
      fileUrls.push(line.slice('- url:'.length).trim().replace(/^['"]|['"]$/g, ''))
    }
  }
  return { version, path: primaryPath, fileUrls }
}

export function resolveArtifactUrl(prefixUrl, relativeOrAbsolute) {
  if (/^https?:\/\//i.test(relativeOrAbsolute)) return relativeOrAbsolute
  const base = prefixUrl.endsWith('/') ? prefixUrl : `${prefixUrl}/`
  const encoded = relativeOrAbsolute
    .split('/')
    .map((segment) => encodeURIComponent(decodeURIComponent(segment)))
    .join('/')
  return `${base}${encoded}`
}

const RELEASE_VERSION_RE = /^(\d+)\.(\d+)\.(\d+)(?:-(canary|beta)\.(\d+))?$/
const CHANNEL_RANK = { canary: 1, beta: 2, production: 3 }

export function parseReleaseVersion(version) {
  const m = RELEASE_VERSION_RE.exec(String(version || '').trim())
  if (!m) return null
  return {
    major: Number(m[1]),
    minor: Number(m[2]),
    patch: Number(m[3]),
    channel: m[4] || 'production',
    pre: Number(m[5] || '0'),
  }
}

export function compareReleaseVersions(a, b) {
  const pa = parseReleaseVersion(a)
  const pb = parseReleaseVersion(b)
  if (!pa || !pb) return 0
  for (const [va, vb] of [
    [pa.major, pb.major],
    [pa.minor, pb.minor],
    [pa.patch, pb.patch],
    [CHANNEL_RANK[pa.channel] || 0, CHANNEL_RANK[pb.channel] || 0],
    [pa.pre, pb.pre],
  ]) {
    if (va !== vb) return va < vb ? -1 : 1
  }
  return 0
}

export function macDmgFilename(channel, version) {
  const product = channel === 'beta' ? 'Stimma Beta' : channel === 'canary' ? 'Stimma Canary' : 'Stimma'
  return `${product}-${version}-arm64.dmg`
}

/**
 * Resolve a reachable strictly-older macOS installer on the same release channel.
 *
 * Squirrel.Mac requires the updated bundle to match the running app's
 * CFBundleIdentifier and codesign designated requirement, so macOS upgrades
 * cannot cross channels (ai.stimma.stimma vs .beta vs .canary).
 */
export async function resolveMacSameChannelBaseline({
  channel,
  candidateMeta,
  baseUrl = DEFAULT_UPDATE_BASE_URL,
  fetchImpl = fetch,
  listGitTags = null,
  maxCanaryLookback = 50,
  maxTagProbes = 15,
}) {
  const candidateVersion = candidateMeta?.version
  if (!candidateVersion || !parseReleaseVersion(candidateVersion)) return null
  const prefix = `${baseUrl.replace(/\/$/, '')}/stimma/${channel}/${TARGET_SPEC['macos-arm64'].feedTarget}`

  const triedUrls = new Set()
  const prev = candidateMeta?.previous
  const prevParsed = prev && typeof prev.version === 'string' ? parseReleaseVersion(prev.version) : null
  if (
    prev &&
    prevParsed &&
    prevParsed.channel === channel &&
    typeof prev.url === 'string' &&
    compareReleaseVersions(prev.version, candidateVersion) < 0
  ) {
    let validPrevUrl = false
    try {
      const prefixUrl = new URL(`${prefix}/`)
      const prevUrl = new URL(prev.url)
      const prevPathname = decodeURIComponent(prevUrl.pathname)
      const expectedVersionPrefix = `${decodeURIComponent(prefixUrl.pathname)}${prev.version}/`
      validPrevUrl =
        prevUrl.origin === prefixUrl.origin &&
        prevPathname.startsWith(expectedVersionPrefix) &&
        prevPathname.toLowerCase().endsWith('.dmg')
    } catch {
      validPrevUrl = false
    }
    if (validPrevUrl) {
      triedUrls.add(prev.url)
      let head = null
      try {
        head = await headUrl(fetchImpl, prev.url)
      } catch {
        head = null
      }
      if (head?.ok && head.size > 0) {
        const filename =
          typeof prev.filename === 'string' && prev.filename
            ? prev.filename
            : macDmgFilename(channel, prev.version)
        return {
          version: prev.version,
          filename,
          url: prev.url,
          source: 'download.json.previous',
        }
      }
    }
  }

  const candidateVersions = []
  const seen = new Set()
  const addCandidate = (ver) => {
    if (!ver || seen.has(ver)) return
    if (compareReleaseVersions(ver, candidateVersion) >= 0) return
    seen.add(ver)
    candidateVersions.push(ver)
  }

  const parsed = parseReleaseVersion(candidateVersion)
  if (channel === 'canary' && parsed.channel === 'canary') {
    const floor = Math.max(1, parsed.pre - maxCanaryLookback)
    for (let n = parsed.pre - 1; n >= floor; n -= 1) {
      addCandidate(`${parsed.major}.${parsed.minor}.${parsed.patch}-canary.${n}`)
    }
  } else if (channel === 'beta' || channel === 'production') {
    if (channel === 'beta' && parsed.channel === 'beta') {
      for (let n = parsed.pre - 1; n >= 1; n -= 1) {
        addCandidate(`${parsed.major}.${parsed.minor}.${parsed.patch}-beta.${n}`)
      }
    }
    const rawTags = typeof listGitTags === 'function' ? await listGitTags() : []
    const tagRe = channel === 'beta' ? /^v(\d+\.\d+\.\d+-beta\.\d+)$/ : /^v(\d+\.\d+\.\d+)$/
    const tagVersions = []
    for (const tag of rawTags || []) {
      const m = tagRe.exec(String(tag || '').trim())
      if (m && compareReleaseVersions(m[1], candidateVersion) < 0) {
        tagVersions.push(m[1])
      }
    }
    tagVersions.sort((a, b) => compareReleaseVersions(b, a))
    for (const ver of tagVersions.slice(0, maxTagProbes)) {
      addCandidate(ver)
    }
    candidateVersions.sort((a, b) => compareReleaseVersions(b, a))
  }

  for (const ver of candidateVersions) {
    const filename = macDmgFilename(channel, ver)
    const url = resolveArtifactUrl(prefix, `${ver}/${filename}`)
    if (triedUrls.has(url)) continue
    triedUrls.add(url)
    let head = null
    try {
      head = await headUrl(fetchImpl, url)
    } catch {
      continue
    }
    if (head.ok && head.size > 0) {
      return {
        version: ver,
        filename,
        url,
        source: channel === 'canary' ? 'r2-canary-probe' : 'git-tag-probe',
      }
    }
  }

  return null
}

async function fetchText(fetchImpl, url) {
  const response = await fetchImpl(url, { redirect: 'follow' })
  if (!response.ok) {
    throw new Error(`HTTP ${response.status} fetching ${url}`)
  }
  return response.text()
}

async function headUrl(fetchImpl, url) {
  const response = await fetchImpl(url, { method: 'HEAD', redirect: 'follow' })
  const size = Number(response.headers.get('content-length') || '0')
  return { ok: response.ok, status: response.status, size }
}

export async function verifyTargetFeed({
  platform,
  channel,
  expectedVersion = '',
  expectedRevision = '',
  baseUrl = DEFAULT_UPDATE_BASE_URL,
  fetchImpl = fetch,
  verifyHeadlessSignature = null,
}) {
  const spec = TARGET_SPEC[platform]
  if (!spec) throw new Error(`Unknown bake platform: ${platform}`)
  const checks = []
  const prefix = `${baseUrl.replace(/\/$/, '')}/stimma/${channel}/${spec.feedTarget}`

  if (spec.kind === 'headless') {
    let payload
    let envelope
    try {
      envelope = JSON.parse(await fetchText(fetchImpl, `${prefix}/latest.json`))
      if (!envelope.payload || !envelope.signature) {
        throw new Error('Signed headless envelope missing payload or signature')
      }
      payload = JSON.parse(Buffer.from(envelope.payload, 'base64').toString('utf8'))
      checks.push({
        stage: 'feed',
        name: `${platform}: signed latest.json readable`,
        status: 'pass',
        detail: `version=${payload.version}`,
      })
    } catch (error) {
      checks.push({
        stage: 'feed',
        name: `${platform}: signed latest.json readable`,
        status: 'fail',
        detail: String(error?.message || error),
      })
      return checks
    }

    if (verifyHeadlessSignature) {
      try {
        await verifyHeadlessSignature(envelope, platform)
        checks.push({
          stage: 'feed',
          name: `${platform}: minisign signature verified`,
          status: 'pass',
        })
      } catch (error) {
        checks.push({
          stage: 'feed',
          name: `${platform}: minisign signature verified`,
          status: 'fail',
          detail: String(error?.message || error),
        })
      }
    }

    if (expectedVersion) {
      checks.push({
        stage: 'feed',
        name: `${platform}: version matches ${expectedVersion}`,
        status: payload.version === expectedVersion ? 'pass' : 'fail',
        detail: `feed=${payload.version} expected=${expectedVersion}`,
      })
    }

    if (expectedRevision) {
      checks.push({
        stage: 'feed',
        name: `${platform}: signed revision matches ${expectedRevision.slice(0, 12)}`,
        status: payload.revision === expectedRevision ? 'pass' : 'fail',
        detail: `feed=${payload.revision || '(missing)'} expected=${expectedRevision}`,
      })
    }

    const head = await headUrl(fetchImpl, payload.url)
    checks.push({
      stage: 'feed',
      name: `${platform}: tarball reachable`,
      status: head.ok && head.size > 0 ? 'pass' : 'fail',
      detail: `${payload.url} -> HTTP ${head.status} (${head.size} bytes)`,
    })
    return checks
  }

  // Desktop target: download.json + latest.json + latest*.yml + artifact HEAD + blockmaps.
  let downloadJson = null
  try {
    downloadJson = JSON.parse(await fetchText(fetchImpl, `${prefix}/download.json`))
    checks.push({
      stage: 'feed',
      name: `${platform}: download.json readable`,
      status: 'pass',
      detail: `version=${downloadJson.version}`,
    })
  } catch (error) {
    checks.push({
      stage: 'feed',
      name: `${platform}: download.json readable`,
      status: 'fail',
      detail: String(error?.message || error),
    })
  }

  let electronManifest = null
  try {
    const yamlText = await fetchText(fetchImpl, `${prefix}/${spec.electronManifest}`)
    electronManifest = parseElectronYaml(yamlText)
    checks.push({
      stage: 'feed',
      name: `${platform}: ${spec.electronManifest} readable`,
      status: electronManifest.version && electronManifest.fileUrls.length > 0 ? 'pass' : 'fail',
      detail: `version=${electronManifest.version} files=${electronManifest.fileUrls.length}`,
    })
  } catch (error) {
    checks.push({
      stage: 'feed',
      name: `${platform}: ${spec.electronManifest} readable`,
      status: 'fail',
      detail: String(error?.message || error),
    })
  }

  if (expectedVersion && downloadJson) {
    checks.push({
      stage: 'feed',
      name: `${platform}: download.json version matches ${expectedVersion}`,
      status: downloadJson.version === expectedVersion ? 'pass' : 'fail',
      detail: `feed=${downloadJson.version} expected=${expectedVersion}`,
    })
  }
  if (expectedVersion && electronManifest) {
    checks.push({
      stage: 'feed',
      name: `${platform}: ${spec.electronManifest} version matches ${expectedVersion}`,
      status: electronManifest.version === expectedVersion ? 'pass' : 'fail',
      detail: `feed=${electronManifest.version} expected=${expectedVersion}`,
    })
  }

  if (downloadJson?.url) {
    const head = await headUrl(fetchImpl, downloadJson.url)
    checks.push({
      stage: 'feed',
      name: `${platform}: primary installer reachable`,
      status: head.ok && head.size > 0 ? 'pass' : 'fail',
      detail: `${downloadJson.url} -> HTTP ${head.status} (${head.size} bytes)`,
    })
  }

  if (electronManifest) {
    for (const rel of electronManifest.fileUrls) {
      const artifactUrl = resolveArtifactUrl(prefix, rel)
      const head = await headUrl(fetchImpl, artifactUrl)
      checks.push({
        stage: 'feed',
        name: `${platform}: updater artifact ${rel} reachable`,
        status: head.ok && head.size > 0 ? 'pass' : 'fail',
        detail: `${artifactUrl} -> HTTP ${head.status} (${head.size} bytes)`,
      })

      if (spec.requiresBlockmap || spec.warnMissingBlockmap) {
        const blockmapUrl = `${artifactUrl}.blockmap`
        const bmHead = await headUrl(fetchImpl, blockmapUrl)
        const ok = bmHead.ok && bmHead.size > 0
        checks.push({
          stage: 'feed',
          name: `${platform}: differential blockmap for ${rel}`,
          status: ok ? 'pass' : spec.requiresBlockmap ? 'fail' : 'warn',
          detail: `${blockmapUrl} -> HTTP ${bmHead.status} (${bmHead.size} bytes)`,
        })
      }
    }
  }

  return checks
}
