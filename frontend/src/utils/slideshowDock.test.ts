import assert from 'node:assert/strict'
import test from 'node:test'

import { DOCK_SNAP, dockZoneFor, initialDockEdge } from './slideshowDock.ts'

test('a saved dock edge wins over everything else', () => {
  assert.equal(initialDockEdge({ controlBarDock: 'left', controlBarHorizontalEdge: 'right' }), 'left')
  assert.equal(initialDockEdge({ controlBarDock: 'top' }), 'top')
  assert.equal(initialDockEdge({ controlBarDock: 'none' }), null)
})

test('profiles from before docking: dragged bars float, the rest dock at the bottom', () => {
  assert.equal(initialDockEdge({ controlBarHorizontalEdge: 'left', controlBarVerticalEdge: 'top' }), null)
  assert.equal(initialDockEdge({}), 'bottom')
  assert.equal(initialDockEdge(null), 'bottom')
  assert.equal(initialDockEdge({ controlBarHorizontalEdge: null }), 'bottom')
})

test('a junk saved edge falls back to the migration rule', () => {
  assert.equal(initialDockEdge({ controlBarDock: 'middle' }), 'bottom')
  assert.equal(initialDockEdge({ controlBarDock: 42, controlBarHorizontalEdge: 'left' }), null)
})

test('edge zones, with top and bottom winning at the corners', () => {
  const w = 1000, h = 600
  assert.equal(dockZoneFor(500, 300, w, h), null)
  assert.equal(dockZoneFor(500, 10, w, h), 'top')
  assert.equal(dockZoneFor(500, 590, w, h), 'bottom')
  assert.equal(dockZoneFor(10, 300, w, h), 'left')
  assert.equal(dockZoneFor(990, 300, w, h), 'right')
  assert.equal(dockZoneFor(10, 10, w, h), 'top')
  assert.equal(dockZoneFor(990, 590, w, h), 'bottom')
  assert.equal(dockZoneFor(DOCK_SNAP, 300, w, h), null)
  assert.equal(dockZoneFor(w - DOCK_SNAP, 300, w, h), null)
})
