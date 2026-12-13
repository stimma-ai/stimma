import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  resolveUpdaterFeed,
  UPDATER_FEED_OVERRIDE_FILENAME,
  updaterFeedConfiguration,
} from '../src/updaterFeed.ts'

test('generic update feeds use R2-compatible single range requests', () => {
  assert.deepEqual(updaterFeedConfiguration('https://updates.example.test/feed'), {
    provider: 'generic',
    url: 'https://updates.example.test/feed',
    useMultipleRangeRequest: false,
  })
})

test('resolveUpdaterFeed ignores override files in default or unset sandboxes', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stimma-feed-test-'))
  try {
    fs.writeFileSync(path.join(dir, UPDATER_FEED_OVERRIDE_FILENAME), 'beta\n')
    const base = 'https://updates.stimma.ai/stimma/production/linux-x86_64/latest-linux.yml'
    assert.deepEqual(resolveUpdaterFeed(base, { dataDir: dir, sandbox: 'default' }), {
      url: base,
      overridden: false,
      allowPrerelease: false,
    })
    assert.deepEqual(resolveUpdaterFeed(base, { dataDir: dir, sandbox: undefined }), {
      url: base,
      overridden: false,
      allowPrerelease: false,
    })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('resolveUpdaterFeed rewrites channel segment in an isolated sandbox', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stimma-feed-test-'))
  try {
    fs.writeFileSync(path.join(dir, UPDATER_FEED_OVERRIDE_FILENAME), 'beta\n')
    const base = 'https://updates.stimma.ai/stimma/production/darwin-aarch64/latest-mac.yml'
    assert.deepEqual(resolveUpdaterFeed(base, { dataDir: dir, sandbox: 'bake-123' }), {
      url: 'https://updates.stimma.ai/stimma/beta/darwin-aarch64/latest-mac.yml',
      overridden: true,
      allowPrerelease: true,
    })
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('resolveUpdaterFeed rejects arbitrary URLs and unknown channels', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stimma-feed-test-'))
  try {
    const base = 'https://updates.stimma.ai/stimma/production/windows-x86_64/latest.yml'
    for (const invalid of [
      'https://evil.example/stimma/beta/windows-x86_64',
      'http://127.0.0.1:48322/stimma/beta/windows-x86_64',
      'staging',
    ]) {
      fs.writeFileSync(path.join(dir, UPDATER_FEED_OVERRIDE_FILENAME), `${invalid}\n`)
      assert.deepEqual(resolveUpdaterFeed(base, { dataDir: dir, sandbox: 'bake-win' }), {
        url: base,
        overridden: false,
        allowPrerelease: false,
      })
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
