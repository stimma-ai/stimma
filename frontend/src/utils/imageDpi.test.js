import { test } from 'node:test'
import assert from 'node:assert/strict'
import { deflateSync } from 'node:zlib'
import { jpegWithDpi, pngWithDpi } from './imageDpi.js'

function chunk(type, data) {
  const out = Buffer.alloc(12 + data.length)
  out.writeUInt32BE(data.length, 0)
  out.write(type, 4, 'ascii')
  data.copy(out, 8)
  return out
}

test('a PNG carries the export resolution', () => {
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(1, 0); ihdr.writeUInt32BE(1, 4); ihdr[8] = 8; ihdr[9] = 2
  const png = Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr), chunk('IDAT', deflateSync(Buffer.from([0, 0, 0, 0]))), chunk('IEND', Buffer.alloc(0)),
  ])
  const out = Buffer.from(pngWithDpi(new Uint8Array(png), 300))
  assert.equal(out.toString('ascii', 37, 41), 'pHYs')
  assert.equal(out.readUInt32BE(41), 11811)
  assert.equal(out[49], 1)
  assert.equal(out.length, png.length + 21)
})

test('a JPEG carries the export resolution', () => {
  const jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0, 16, 0x4a, 0x46, 0x49, 0x46, 0, 1, 1, 0, 0, 1, 0, 1, 0, 0])
  const out = jpegWithDpi(jpeg, 300)
  assert.deepEqual([...out.subarray(13, 18)], [1, 1, 44, 1, 44])
})
