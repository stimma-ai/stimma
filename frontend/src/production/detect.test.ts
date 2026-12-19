import assert from 'node:assert/strict'
import test from 'node:test'

import { isProductionRevision, isProductionSidecar } from './detect.ts'

test('a version is a timeline video only while its source is available', () => {
  const source = { format: 'production.source', status: 'available' }
  assert.equal(isProductionRevision({ sidecars: [{ format: 'scalable_image.source', status: 'available' }, source] }), true)
  assert.equal(isProductionRevision({ sidecars: [{ ...source, status: 'pending' }] }), false)
  assert.equal(isProductionRevision({ sidecars: [] }), false)
  assert.equal(isProductionRevision(null), false)
  assert.equal(isProductionSidecar(source), true)
  assert.equal(isProductionSidecar({ format: 'subtitles.vtt' }), false)
})
