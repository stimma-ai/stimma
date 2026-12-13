import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import test from 'node:test'

import { evaluateVerdict, renderHtmlReport, renderMarkdownSummary } from '../lib/verdict.mjs'
import {
  parseElectronYaml,
  resolveArtifactUrl,
  verifyMinisignEnvelope,
  verifyTargetFeed,
} from '../lib/feeds.mjs'

test('evaluateVerdict returns safe when all expected platforms pass with zero failures', () => {
  const result = evaluateVerdict({
    expectedPlatforms: ['linux-x64', 'windows-x64'],
    reports: [
      { platform: 'linux-x64', durationMs: 1200, checks: [{ stage: 'install', name: 'boot', status: 'pass' }] },
      { platform: 'windows-x64', durationMs: 2400, checks: [{ stage: 'migrate', name: 'alembic', status: 'pass' }] },
    ],
    channel: 'beta',
    version: '1.0.19-beta.4',
    commit: 'abc1234',
  })
  assert.equal(result.verdict, 'safe')
  assert.deepEqual(result.missingPlatforms, [])
  assert.deepEqual(result.newFailures, [])
  assert.match(renderMarkdownSummary(result), /SAFE TO RELEASE/)
  assert.match(renderHtmlReport(result), /SAFE/)
})

test('evaluateVerdict returns blocked when an expected platform report is missing or empty', () => {
  const missing = evaluateVerdict({
    expectedPlatforms: ['linux-x64', 'windows-x64'],
    reports: [{ platform: 'linux-x64', checks: [{ stage: 'install', name: 'boot', status: 'pass' }] }],
  })
  assert.equal(missing.verdict, 'blocked')
  assert.deepEqual(missing.missingPlatforms, ['windows-x64'])

  const empty = evaluateVerdict({
    expectedPlatforms: ['linux-x64'],
    reports: [{ platform: 'linux-x64', checks: [{ stage: 'update', name: 'skip only', status: 'skip' }] }],
  })
  assert.equal(empty.verdict, 'blocked')
  assert.deepEqual(empty.emptyPlatforms, ['linux-x64'])
})

test('evaluateVerdict classifies known-only vs new failures using scoped known-issues rules', () => {
  const knownIssues = [
    {
      id: 'macos-zip-blockmap',
      issue: '#999',
      platforms: ['macos-arm64'],
      stage: 'feed',
      match: 'blockmap',
      note: 'tracked macOS zip blockmap',
    },
  ]
  const knownOnly = evaluateVerdict({
    expectedPlatforms: ['macos-arm64'],
    knownIssues,
    reports: [
      {
        platform: 'macos-arm64',
        checks: [
          { stage: 'install', name: 'boot', status: 'pass' },
          { stage: 'feed', name: 'zip blockmap 404', status: 'fail', detail: 'HTTP 404' },
        ],
      },
    ],
  })
  assert.equal(knownOnly.verdict, 'known_only')
  assert.equal(knownOnly.knownFailures.length, 1)

  // Same match on a different platform must NOT be waived.
  const wrongPlatform = evaluateVerdict({
    expectedPlatforms: ['windows-x64'],
    knownIssues,
    reports: [
      {
        platform: 'windows-x64',
        checks: [
          { stage: 'install', name: 'boot', status: 'pass' },
          { stage: 'feed', name: 'exe blockmap 404', status: 'fail', detail: 'HTTP 404' },
        ],
      },
    ],
  })
  assert.equal(wrongPlatform.verdict, 'blocked')
  assert.equal(wrongPlatform.newFailures.length, 1)
})

test('parseElectronYaml and verifyTargetFeed validate manifests and detect missing blockmaps', async () => {
  const yml = [
    'version: 1.0.19-beta.4',
    'files:',
    '  - url: Stimma-Beta-Setup-1.0.19-beta.4.exe',
    '    sha512: abc',
    '    size: 100',
    'path: Stimma-Beta-Setup-1.0.19-beta.4.exe',
  ].join('\n')
  const parsed = parseElectronYaml(yml)
  assert.equal(parsed.version, '1.0.19-beta.4')
  assert.deepEqual(parsed.fileUrls, ['Stimma-Beta-Setup-1.0.19-beta.4.exe'])
  assert.equal(
    resolveArtifactUrl('https://updates.stimma.ai/stimma/beta/windows-x86_64', 'Stimma Setup.exe'),
    'https://updates.stimma.ai/stimma/beta/windows-x86_64/Stimma%20Setup.exe',
  )

  const fakeFetch = async (url, init = {}) => {
    if (init.method === 'HEAD') {
      if (url.endsWith('.blockmap')) return new Response(null, { status: 404 })
      return new Response(null, { status: 200, headers: { 'content-length': '12345' } })
    }
    if (url.endsWith('/download.json')) {
      return new Response(
        JSON.stringify({
          version: '1.0.19-beta.4',
          url: 'https://updates.stimma.ai/stimma/beta/windows-x86_64/1.0.19-beta.4/Stimma-Beta-Setup-1.0.19-beta.4.exe',
        }),
        { status: 200 },
      )
    }
    if (url.endsWith('/latest.yml')) return new Response(yml, { status: 200 })
    return new Response('not found', { status: 404 })
  }

  const checks = await verifyTargetFeed({
    platform: 'windows-x64',
    channel: 'beta',
    expectedVersion: '1.0.19-beta.4',
    fetchImpl: fakeFetch,
  })
  const blockmapCheck = checks.find((c) => c.name.includes('differential blockmap'))
  assert.equal(blockmapCheck?.status, 'fail')
})

function buildSignedEnvelope(payloadBytes, { alg = 'ED', keyId = Buffer.from('0102030405060708', 'hex'), trustedComment = 'timestamp:1\tfile:manifest.json' } = {}) {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519')
  const spkiDer = publicKey.export({ format: 'der', type: 'spki' })
  const rawPub = spkiDer.subarray(spkiDer.length - 32)
  const pubKeyText = [
    'untrusted comment: minisign public key: test',
    Buffer.concat([Buffer.from('Ed'), keyId, rawPub]).toString('base64'),
  ].join('\n')

  const dataToSign = alg === 'ED' ? crypto.createHash('blake2b512').update(payloadBytes).digest() : payloadBytes
  const primarySig = crypto.sign(null, dataToSign, privateKey)
  const globalSig = crypto.sign(null, Buffer.concat([primarySig, Buffer.from(trustedComment, 'utf8')]), privateKey)
  const sigText = [
    'untrusted comment: signature from bake test',
    Buffer.concat([Buffer.from(alg), keyId, primarySig]).toString('base64'),
    `trusted comment: ${trustedComment}`,
    globalSig.toString('base64'),
  ].join('\n')

  return {
    pubKeyText,
    envelope: {
      payload: payloadBytes.toString('base64'),
      signature: Buffer.from(sigText, 'utf8').toString('base64'),
    },
  }
}

test('verifyMinisignEnvelope validates Ed and ED signatures and rejects tampering', async () => {
  const payload = Buffer.from(
    JSON.stringify({
      version: '1.0.19-beta.4',
      url: 'https://updates.stimma.ai/stimma/beta/headless-linux-x86_64/stimma.tar.gz',
      sha256: 'abc',
    }),
  )

  const prehashed = buildSignedEnvelope(payload, { alg: 'ED' })
  assert.equal(verifyMinisignEnvelope(prehashed.envelope, prehashed.pubKeyText), true)

  const legacy = buildSignedEnvelope(payload, { alg: 'Ed' })
  assert.equal(verifyMinisignEnvelope(legacy.envelope, legacy.pubKeyText), true)

  // Tampered payload fails verification.
  const tamperedPayload = {
    ...prehashed.envelope,
    payload: Buffer.from('{"version":"9.9.9"}').toString('base64'),
  }
  assert.throws(() => verifyMinisignEnvelope(tamperedPayload, prehashed.pubKeyText), /payload signature invalid/i)

  // Wrong public key (key ID mismatch) fails verification.
  const other = buildSignedEnvelope(payload, { alg: 'ED', keyId: Buffer.from('ffffffffffffffff', 'hex') })
  assert.throws(() => verifyMinisignEnvelope(prehashed.envelope, other.pubKeyText), /key ID mismatch/i)

  // verifyTargetFeed surfaces signature verification failure as a fail check.
  const fakeFetch = async (url, init = {}) => {
    if (init.method === 'HEAD') {
      return new Response(null, { status: 200, headers: { 'content-length': '42' } })
    }
    return new Response(JSON.stringify(tamperedPayload), { status: 200 })
  }
  const checks = await verifyTargetFeed({
    platform: 'headless-amd64',
    channel: 'beta',
    fetchImpl: fakeFetch,
    verifyHeadlessSignature: (env) => verifyMinisignEnvelope(env, prehashed.pubKeyText),
  })
  const sigCheck = checks.find((c) => c.name.includes('minisign signature verified'))
  assert.equal(sigCheck?.status, 'fail')
})

test('evaluateVerdict blocks on unwaived skips and missing mandatory stages in full bakes', () => {
  const skippedUpgrade = evaluateVerdict({
    expectedPlatforms: ['linux-x64'],
    requireFullStages: true,
    reports: [
      {
        platform: 'linux-x64',
        checks: [
          { stage: 'install', name: 'boot', status: 'pass' },
          { stage: 'migrate', name: 'alembic', status: 'pass' },
          { stage: 'channels', name: 'cache', status: 'pass' },
          { stage: 'smoke', name: 'cdp', status: 'pass' },
          { stage: 'update', name: 'prior hop', status: 'skip', detail: 'no override seam' },
        ],
      },
    ],
  })
  assert.equal(skippedUpgrade.verdict, 'blocked')

  const missingUpdateStage = evaluateVerdict({
    expectedPlatforms: ['linux-x64'],
    requireFullStages: true,
    reports: [
      {
        platform: 'linux-x64',
        checks: [
          { stage: 'install', name: 'boot', status: 'pass' },
          { stage: 'migrate', name: 'alembic', status: 'pass' },
          { stage: 'channels', name: 'cache', status: 'pass' },
          { stage: 'smoke', name: 'cdp', status: 'pass' },
        ],
      },
    ],
  })
  assert.equal(missingUpdateStage.verdict, 'blocked')

  const waivedTransitional = evaluateVerdict({
    expectedPlatforms: ['linux-x64'],
    requireFullStages: true,
    knownIssues: [
      {
        id: 'pre-override-baseline',
        issue: '#100',
        platforms: ['linux-x64'],
        stage: 'update',
        match: 'predates update-feed-override.txt',
      },
    ],
    reports: [
      {
        platform: 'linux-x64',
        checks: [
          { stage: 'install', name: 'boot', status: 'pass' },
          { stage: 'migrate', name: 'alembic', status: 'pass' },
          { stage: 'channels', name: 'cache', status: 'pass' },
          { stage: 'smoke', name: 'cdp', status: 'pass' },
          {
            stage: 'update',
            name: 'cross-channel upgrade requires update-feed-override.txt seam',
            status: 'fail',
            detail: 'prior release 1.0.18 predates update-feed-override.txt seam',
          },
        ],
      },
    ],
  })
  assert.equal(waivedTransitional.verdict, 'known_only')
})

test('verifyTargetFeed enforces expected headless signed revision', async () => {
  const payload = Buffer.from(
    JSON.stringify({
      version: '1.0.19-beta.4',
      revision: '1111111111111111111111111111111111111111',
      url: 'https://updates.stimma.ai/stimma/beta/headless-linux-x86_64/stimma.tar.gz',
      sha256: 'abc',
    }),
  )
  const signed = buildSignedEnvelope(payload, { alg: 'ED' })
  const fakeFetch = async (_url, init = {}) => {
    if (init.method === 'HEAD') {
      return new Response(null, { status: 200, headers: { 'content-length': '128' } })
    }
    return new Response(JSON.stringify(signed.envelope), { status: 200 })
  }

  const matching = await verifyTargetFeed({
    platform: 'headless-amd64',
    channel: 'beta',
    expectedVersion: '1.0.19-beta.4',
    expectedRevision: '1111111111111111111111111111111111111111',
    fetchImpl: fakeFetch,
    verifyHeadlessSignature: (env) => verifyMinisignEnvelope(env, signed.pubKeyText),
  })
  assert.equal(matching.every((c) => c.status === 'pass'), true)

  const mismatched = await verifyTargetFeed({
    platform: 'headless-amd64',
    channel: 'beta',
    expectedVersion: '1.0.19-beta.4',
    expectedRevision: '2222222222222222222222222222222222222222',
    fetchImpl: fakeFetch,
    verifyHeadlessSignature: (env) => verifyMinisignEnvelope(env, signed.pubKeyText),
  })
  const revCheck = mismatched.find((c) => c.name.includes('signed revision matches'))
  assert.equal(revCheck?.status, 'fail')
})
