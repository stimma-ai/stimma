import assert from 'node:assert/strict'
import test from 'node:test'
import { useMediaList, type MediaItem } from './useMediaList.ts'

const picture = (asset_id: number, file_hash: string): MediaItem => ({ asset_id, file_hash, file_format: 'png' })

test('a silent reload shows a new version that kept its place', async () => {
  let items = [picture(1, 'a'), picture(2, 'b'), picture(3, 'c')]
  const list = useMediaList({ fetchMedia: async () => ({ items, total: 3 }), buildFilterParams: () => ({}) })
  await list.loadPage(0)
  assert.equal(await list.silentReload(), false)
  items = [picture(1, 'a'), picture(2, 'b2'), picture(3, 'c')]
  assert.equal(await list.silentReload(), true)
  assert.equal(list.getItem(1)?.file_hash, 'b2')
})

test('a slow reload read before the new version does not put the old picture back', async () => {
  const answers: Array<(items: MediaItem[]) => void> = []
  let wait = false
  const list = useMediaList({
    fetchMedia: () => wait
      ? new Promise(resolve => answers.push(items => resolve({ items, total: 1 })))
      : Promise.resolve({ items: [picture(1, 'old')], total: 1 }),
    buildFilterParams: () => ({}),
  })
  await list.loadPage(0)
  wait = true
  const before = list.silentReload()
  const after = list.silentReload()
  answers[1]([picture(1, 'new')])
  await after
  answers[0]([picture(1, 'old')])
  await before
  assert.equal(list.getItem(0)?.file_hash, 'new')
})

test('nor when the new version also moved to the front', async () => {
  const answers: Array<(items: MediaItem[]) => void> = []
  let wait = false
  const list = useMediaList({
    fetchMedia: () => wait
      ? new Promise(resolve => answers.push(items => resolve({ items, total: 2 })))
      : Promise.resolve({ items: [picture(1, 'a'), picture(2, 'old')], total: 2 }),
    buildFilterParams: () => ({}),
  })
  await list.loadPage(0)
  wait = true
  const before = list.silentReload()
  const after = list.silentReload()
  answers[1]([picture(2, 'new'), picture(1, 'a')])
  await after
  answers[0]([picture(1, 'a'), picture(2, 'old')])
  await before
  assert.equal(list.getItem(0)?.file_hash, 'new')
})

test('a page still loading when a version lands does not bring the old picture back', async () => {
  let current = [picture(1, 'old')]
  let hold: Promise<void> | null = null
  const list = useMediaList({
    fetchMedia: async () => { const items = current; const gate = hold; hold = null; await gate; return { items, total: 1 } },
    buildFilterParams: () => ({}),
  })
  let release = () => {}
  hold = new Promise(resolve => { release = resolve })
  const page = list.loadPage(0)
  current = [picture(1, 'new')]
  await list.silentReload()
  release()
  await page
  assert.equal(list.getItem(0)?.file_hash, 'new')
})
