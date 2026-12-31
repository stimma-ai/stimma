import assert from 'node:assert/strict'
import test from 'node:test'
import { followEditorSaves } from './followEditorSaves.ts'

const load = async (id: number) => ({ id, file_path: `/m/${id}.png`, file_hash: `h${id}`, width: 50, height: 40 })
const input = (mediaId: number, extra = {}) => ({ path: `/m/${mediaId}.png`, filename: `${mediaId}.png`, mediaId, ...extra })

test('an input holding the picture that was edited moves to the edited one', async () => {
  const items = [input(1), input(5)]
  assert.deepEqual(await followEditorSaves(() => items, [{ previousMediaId: 1, mediaId: 2 }], load), [
    { mediaId: 2, hash: 'h2', path: '/m/2.png', filename: '2.png', width: 50, height: 40 },
    items[1],
  ])
})

test('inputs adjusted in place, or replaced while loading, are left alone', async () => {
  const saves = [{ previousMediaId: 1, mediaId: 2 }]
  assert.equal(await followEditorSaves(() => [input(1, { _crop: { x: 0 } })], saves, load), null)
  assert.equal(await followEditorSaves(() => [input(3)], [{ previousMediaId: null, mediaId: 2 }], load), null)
  let items = [input(1)]
  const slow = async (id: number) => { items = [input(9)]; return load(id) }
  assert.deepEqual(await followEditorSaves(() => items, saves, slow), [input(9)])
})

test('saves are followed to the last one, and undone ones lead back', async () => {
  const saves = [{ previousMediaId: 1, mediaId: 2 }, { previousMediaId: 2, mediaId: 3 }]
  assert.equal((await followEditorSaves(() => [input(1)], saves, load))?.[0].mediaId, 3)
  assert.equal(await followEditorSaves(() => [input(1)], [saves[0], { previousMediaId: 2, mediaId: 1 }], load), null)
})

test('a slot masked while its edit loads keeps its picture; the others move', async () => {
  let masked = false
  const slow = async (id: number) => { masked = true; return load(id) }
  const moved = await followEditorSaves(
    () => [input(1), input(1)], [{ previousMediaId: 1, mediaId: 2 }], slow, index => masked && index === 0)
  assert.deepEqual(moved?.map(item => item.mediaId), [1, 2])
})
