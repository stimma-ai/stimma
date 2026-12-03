import assert from 'node:assert/strict'
import test from 'node:test'

import { mediaIdOfRef, pictureAnchor } from './sheetHtml.ts'

// CSS scoping needs a real CSS engine: tests/contactSheetHtml.browser.test.mjs.
test('refs resolve to media ids', () => {
  assert.equal(mediaIdOfRef('media:12'), 12)
  assert.equal(mediaIdOfRef('12'), 12)
  assert.equal(mediaIdOfRef('asset:3'), null)
  assert.equal(mediaIdOfRef(''), null)
})

test("a picture's review lives on the first tile showing it, else its entry", () => {
  const tile = (id: string, attrs: Record<string, string>) => ({ id, getAttribute: (name: string) => attrs[name] ?? null })
  const root = { querySelectorAll: () => [tile('a', { ref: 'media:4' }), tile('cmp', { b: 'media:7' }), tile('b', { ref: 'media:7' })] } as unknown as Element
  const entry = (mediaId: number, id = 'entry') => ({ id, ref: '', mediaId, caption: '', section: '' })
  assert.equal(pictureAnchor(root, entry(7)), 'cmp')
  assert.equal(pictureAnchor(root, entry(4)), 'a')
  assert.equal(pictureAnchor(root, entry(9, 'x')), 'x')
  assert.equal(pictureAnchor(null, entry(9, 'x')), 'x')
  assert.equal(pictureAnchor(root, null), '')
})
