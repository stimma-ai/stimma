import assert from 'node:assert/strict'
import test from 'node:test'
import { setEditorDirty } from './editorDirtyState.ts'
import { hasPendingEditorSaves, onEditorSaved, registerEditor, settleEditorEdits, trackEditorSave } from './editorSaves.ts'

test('a save already on its way is waited for, then newer edits are saved too', async () => {
  let finish!: (save: { previousMediaId: number; mediaId: number }) => void
  trackEditorSave(1, new Promise(resolve => { finish = resolve }))
  const unregister = registerEditor(1, async () => {
    setEditorDirty(1, false)
    return { previousMediaId: 11, mediaId: 12 }
  })
  setEditorDirty(1, true)
  const settled = settleEditorEdits([1, 1, null, 2])
  finish({ previousMediaId: 10, mediaId: 11 })
  // Both the picture before the first save and the one between them are gone.
  assert.deepEqual(await settled, [
    { previousMediaId: 10, mediaId: 12 },
    { previousMediaId: 11, mediaId: 12 },
  ])
  assert.equal(hasPendingEditorSaves(), false)
  unregister()
})

test('a clean editor is left alone and a failed save is reported', async () => {
  let asked = 0
  const unregister = registerEditor(3, async () => { asked++; throw new Error('offline') })
  assert.deepEqual(await settleEditorEdits([3]), [])
  assert.equal(asked, 0)
  setEditorDirty(3, true)
  await assert.rejects(settleEditorEdits([3]), /offline/)
  assert.equal(asked, 1)
  setEditorDirty(3, false)
  unregister()
})

test('followers hear of a save before it stops being pending', async () => {
  const heard: boolean[] = []
  const stop = onEditorSaved(() => heard.push(hasPendingEditorSaves()))
  await trackEditorSave(4, Promise.resolve({ previousMediaId: 1, mediaId: 2 }))
  await trackEditorSave(4, Promise.resolve(null))
  stop()
  assert.deepEqual(heard, [true])
})
