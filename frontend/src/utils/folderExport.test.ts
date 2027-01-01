import assert from 'node:assert/strict'
import test from 'node:test'

import { exportItemsToFolder, filenameFromDisposition, type ExportFolder } from './folderExport.ts'

const ids = Array.from({ length: 12 }, (_, i) => i + 1)
const file = (id: number) => ({ blob: new Blob([String(id)]), filename: `${id}.png`, isFolder: false })

function memoryFolder(onWrite = (_name: string) => {}) {
  const written: string[] = []
  const folder: ExportFolder = {
    label: 'Out',
    async write(name) { onWrite(name); written.push(name); return `/out/${name}` },
    async unpack() { written.push('unpacked'); return '/out/unpacked' },
  }
  return { folder, written }
}

test('items are written as they arrive, a few at a time', async () => {
  const { folder, written } = memoryFolder()
  let running = 0
  let most = 0
  const progress: number[] = []
  const result = await exportItemsToFolder({
    ids, folder, signal: new AbortController().signal, onProgress: done => progress.push(done),
    async fetchItem(id) {
      most = Math.max(most, ++running)
      await new Promise(resolve => setTimeout(resolve, 1))
      running--
      return { ...file(id), isFolder: id === 5 }
    },
  })
  assert.equal(most, 3)
  assert.equal(written.length, 12)
  assert.ok(written.includes('unpacked'))
  assert.deepEqual(progress, ids)
  assert.deepEqual(result.remaining, [])
  assert.equal(result.exported, 12)
})

test('an item that fails is left to retry and the rest still export', async () => {
  const { folder, written } = memoryFolder()
  const result = await exportItemsToFolder({
    ids, folder, signal: new AbortController().signal, onProgress() {},
    async fetchItem(id) { if (id % 4 === 0) throw new Error('gone'); return file(id) },
  })
  assert.deepEqual(result.remaining, [4, 8, 12])
  assert.equal(written.length, 9)
  assert.equal(result.writeError, null)
})

test('a folder that cannot be written ends the export', async () => {
  let fetched = 0
  const { folder } = memoryFolder(name => { if (name === '2.png') throw new Error('disk full') })
  const result = await exportItemsToFolder({
    ids, folder, signal: new AbortController().signal, onProgress() {},
    async fetchItem(id) { fetched++; return file(id) },
  })
  assert.equal((result.writeError as Error).message, 'disk full')
  assert.ok(result.remaining.includes(2))
  assert.equal(result.stopped, false)
  assert.ok(fetched < ids.length)
})

test('stopping keeps what was written and reports the rest', async () => {
  const stop = new AbortController()
  const { folder, written } = memoryFolder()
  const result = await exportItemsToFolder({
    ids, folder, signal: stop.signal, onProgress: done => { if (done === 4) stop.abort() },
    fetchItem: async id => file(id),
  })
  assert.equal(result.stopped, true)
  assert.equal(result.exported, written.length)
  assert.equal(result.exported + result.remaining.length, ids.length)
  assert.ok(result.remaining.length > 0)
})

test('download names are read in both header forms', () => {
  assert.equal(filenameFromDisposition('attachment; filename="a b.png"', 'x'), 'a b.png')
  assert.equal(filenameFromDisposition("attachment; filename*=utf-8''caf%C3%A9%20%F0%9F%A6%8A.png", 'x'), 'café 🦊.png')
  assert.equal(filenameFromDisposition(undefined, 'x'), 'x')
})
