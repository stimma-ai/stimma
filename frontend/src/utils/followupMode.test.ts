import assert from 'node:assert/strict'
import test from 'node:test'

import {
  formatFollowupShortcutHint,
  normalizeFollowupMode,
  oppositeFollowupMode,
} from './followupMode.ts'

test('normalizeFollowupMode defaults safely to steer and accepts object or string', () => {
  assert.equal(normalizeFollowupMode(undefined), 'steer')
  assert.equal(normalizeFollowupMode(null), 'steer')
  assert.equal(normalizeFollowupMode('unknown'), 'steer')
  assert.equal(normalizeFollowupMode('steer'), 'steer')
  assert.equal(normalizeFollowupMode('queue'), 'queue')
  assert.equal(normalizeFollowupMode({ mode: 'queue' }), 'queue')
  assert.equal(normalizeFollowupMode({ mode: 'steer' }), 'steer')
  assert.equal(normalizeFollowupMode({ mode: 'bogus' }), 'steer')
})

test('oppositeFollowupMode inverts steer and queue', () => {
  assert.equal(oppositeFollowupMode('steer'), 'queue')
  assert.equal(oppositeFollowupMode('queue'), 'steer')
})

test('formatFollowupShortcutHint reflects active default mode, platform symbols, and queued recall', () => {
  assert.equal(
    formatFollowupShortcutHint('steer', { isMac: false, hasEditableQueued: false }),
    'Enter to steer · Alt+Enter to queue · Shift+Alt+Enter to restart',
  )
  assert.equal(
    formatFollowupShortcutHint('queue', { isMac: true, hasEditableQueued: true }),
    'Enter to queue · ⌥Enter to steer · ⇧⌥Enter to restart · ⌥↑ to edit queued',
  )
})
