import assert from 'node:assert/strict'
import test from 'node:test'

import { backgroundNoticeText } from './chatNotices.js'

test('messages the person wrote have no notice', () => {
  assert.equal(backgroundNoticeText(null), null)
  assert.equal(backgroundNoticeText({ attachments: [] }), null)
})

test('each way work ends has its line', () => {
  const line = task => backgroundNoticeText({ background_task: task })
  assert.equal(line({ id: 'bg-1', label: 'Stills', state: 'completed' }), 'Background work finished: Stills')
  assert.equal(line({ id: 'bg-1', label: 'Running code', state: 'failed' }), 'Background work ended with an error')
  assert.equal(line({ id: 'bg-1', label: 'Stills', state: 'interrupted', generations: 2 }), 'Background work was interrupted by a restart: Stills')
  assert.equal(line({ state: 'interrupted', generations: 1 }), 'A generation was interrupted by a restart')
  assert.equal(line({ state: 'interrupted', generations: 3 }), '3 generations were interrupted by a restart')
  assert.equal(line({ state: 'interrupted' }), 'Work was interrupted by a restart')
  assert.equal(line({ state: 'interrupted', resumed: true, cut: true }), 'Stimma restarted. Picking up where it left off')
  assert.equal(line({ state: 'stopped' }), 'Background work was stopped')
})

test('notices saved by earlier versions, with no task, are still notices', () => {
  assert.equal(backgroundNoticeText({ background_task: null }), 'Work was interrupted by a restart')
  assert.equal(backgroundNoticeText({ runtime_job: 7 }), 'Background work finished')
})
