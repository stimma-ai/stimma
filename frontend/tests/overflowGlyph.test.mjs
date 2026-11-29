// DESIGN.md §1.10: one overflow glyph, horizontal dots. Vertical dots (the
// heroicon, its hand-copied path, or stacked circles) must not come back.
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import assert from 'node:assert/strict'

const src = fileURLToPath(new URL('../src', import.meta.url))
const VERTICAL = [/EllipsisVertical/, /M12 6\.75a\.75\.75 0 1 ?1 ?0-1\.5/, /cx="12" cy="5" r="2"\/><circle cx="12" cy="12"/, /⋮/]

function files(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap(e => {
    const p = join(dir, e.name)
    if (e.isDirectory()) return files(p)
    return /\.(vue|ts|js)$/.test(e.name) && !/\.test\./.test(e.name) ? [p] : []
  })
}

test('no vertical overflow dots anywhere in the app', () => {
  const offenders = files(src).filter(f => VERTICAL.some(re => re.test(readFileSync(f, 'utf8'))))
  assert.deepEqual(offenders.map(f => f.slice(src.length + 1)), [])
})
