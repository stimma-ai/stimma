/**
 * Resolution metadata for images encoded in the app, so print software reads
 * an exported print at its physical size. The browser's encoders leave it out.
 * PNG gets a pHYs chunk, JPEG its JFIF density. Other formats pass through.
 */

let crcTable = null
function crc32(bytes) {
  if (!crcTable) {
    crcTable = new Uint32Array(256)
    for (let n = 0; n < 256; n++) {
      let c = n
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
      crcTable[n] = c >>> 0
    }
  }
  let crc = 0xffffffff
  for (const byte of bytes) crc = crcTable[(crc ^ byte) & 0xff] ^ (crc >>> 8)
  return (crc ^ 0xffffffff) >>> 0
}

const PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]

/** The PNG with a pHYs chunk for `dpi` right after its header chunk. */
export function pngWithDpi(bytes, dpi) {
  if (!PNG_SIGNATURE.every((b, i) => bytes[i] === b)) return bytes
  const ihdrEnd = 8 + 4 + 4 + 13 + 4
  const ppm = Math.round(dpi / 0.0254)
  const chunk = new Uint8Array(4 + 4 + 9 + 4)
  const view = new DataView(chunk.buffer)
  view.setUint32(0, 9)
  chunk.set([0x70, 0x48, 0x59, 0x73], 4) // pHYs
  view.setUint32(8, ppm)
  view.setUint32(12, ppm)
  chunk[16] = 1 // per meter
  view.setUint32(17, crc32(chunk.subarray(4, 17)))
  const out = new Uint8Array(bytes.length + chunk.length)
  out.set(bytes.subarray(0, ihdrEnd), 0)
  out.set(chunk, ihdrEnd)
  out.set(bytes.subarray(ihdrEnd), ihdrEnd + chunk.length)
  return out
}

/** The JPEG with its JFIF density set to `dpi`. */
export function jpegWithDpi(bytes, dpi) {
  const jfif = bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff && bytes[3] === 0xe0
    && String.fromCharCode(...bytes.subarray(6, 10)) === 'JFIF' && bytes[10] === 0
  if (!jfif) return bytes
  const out = new Uint8Array(bytes)
  const density = Math.max(1, Math.min(0xffff, Math.round(dpi)))
  out[13] = 1 // dots per inch
  out[14] = density >> 8
  out[15] = density & 0xff
  out[16] = density >> 8
  out[17] = density & 0xff
  return out
}

export async function blobWithDpi(blob, dpi) {
  if (!(dpi > 0)) return blob
  const bytes = new Uint8Array(await blob.arrayBuffer())
  if (blob.type === 'image/png') return new Blob([pngWithDpi(bytes, dpi)], { type: blob.type })
  if (blob.type === 'image/jpeg') return new Blob([jpegWithDpi(bytes, dpi)], { type: blob.type })
  return blob
}
