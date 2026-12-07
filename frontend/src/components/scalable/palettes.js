/**
 * Palettes for a Scalable Image's color controls.
 *
 * A palette sets whole colors. One written for the image names a color for
 * each control. One from the browser is a bare list of colors, laid onto the
 * controls light to light and dark to dark. Tints and shifts of a palette are
 * for the image's program to offer, not for this file.
 */

// ---- color math ---------------------------------------------------------------

function hexToRgb(hex) {
  const m = /^#?([0-9a-f]{6})/i.exec(String(hex))
  const n = m ? parseInt(m[1], 16) : 0
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255].map(v => v / 255)
}
const toLinear = v => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)

export function hexToOklch(hex) {
  const [r, g, b] = hexToRgb(hex).map(toLinear)
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
  const L = 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s
  const A = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s
  const B = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s
  return { l: L, c: Math.hypot(A, B), h: Math.atan2(B, A) }
}

const lightness = hex => hexToOklch(hex).l
const lower = hex => String(hex).toLowerCase()
const colorControls = specs => specs.filter(spec => spec.kind === 'color').map(spec => spec.name)

/** A palette's colors as a list, whichever way it was written. */
export function paletteColors(palette) {
  return Array.isArray(palette.colors) ? palette.colors : Object.values(palette.colors || {})
}

// ---- applying -----------------------------------------------------------------

/**
 * A palette on an image's color controls, as { control: hex }. One written for the
 * image already says which color goes where. A bare list is matched by
 * lightness against the saved colors, so the paper stays the pale one.
 */
export function assignPalette(palette, specs, saved) {
  const names = colorControls(specs)
  if (!Array.isArray(palette.colors)) return Object.fromEntries(names.filter(name => palette.colors?.[name] != null).map(name => [name, palette.colors[name]]))
  const controls = [...names].sort((a, b) => lightness(saved[a]) - lightness(saved[b]))
  const colors = [...palette.colors].sort((a, b) => lightness(a) - lightness(b))
  return Object.fromEntries(controls.map((name, index) => [name, colors[Math.min(index, colors.length - 1)]]))
}

/** The palette these colors are, in any arrangement, if it is one of these. */
export function matchPalette(palettes, specs, values) {
  const names = colorControls(specs)
  if (names.length < 2) return null
  const now = names.map(name => lower(values[name])).sort().join()
  return (palettes || []).find(palette => paletteColors(palette).map(lower).sort().join() === now) || null
}

/**
 * The same colors on different controls: the next arrangement, cycling through
 * all of them. Stateless, so it picks up from whatever is on screen.
 */
export function nextArrangement(specs, values) {
  const names = colorControls(specs)
  const colors = names.map(name => lower(values[name]))
  let i = colors.length - 2
  while (i >= 0 && colors[i] >= colors[i + 1]) i--
  if (i < 0) colors.reverse()
  else {
    let j = colors.length - 1
    while (colors[j] <= colors[i]) j--
    ;[colors[i], colors[j]] = [colors[j], colors[i]]
    colors.push(...colors.splice(i + 1).reverse())
  }
  return Object.fromEntries(names.map((name, index) => [name, colors[index]]))
}

// ---- browsing -----------------------------------------------------------------

export const HUE_FAMILIES = [
  { key: 'red', label: 'Red', swatch: '#d8433b' },
  { key: 'orange', label: 'Orange', swatch: '#ee8a2c' },
  { key: 'yellow', label: 'Yellow', swatch: '#f0cf3c' },
  { key: 'green', label: 'Green', swatch: '#4f9d57' },
  { key: 'blue', label: 'Blue', swatch: '#3d78c8' },
  { key: 'purple', label: 'Purple', swatch: '#8658b8' },
  { key: 'pink', label: 'Pink', swatch: '#e889ad' },
  { key: 'neutral', label: 'Neutral', swatch: '#8c8a86' },
]

export function hueFamily(hex) {
  const { l, c, h } = hexToOklch(hex)
  if (c < 0.04) return 'neutral'
  const deg = ((h * 180) / Math.PI + 360) % 360
  if (deg < 20 || deg >= 345) return l > 0.72 ? 'pink' : 'red'
  if (deg < 40) return 'red'
  if (deg < 75) return 'orange'
  if (deg < 110) return 'yellow'
  if (deg < 170) return 'green'
  if (deg < 280) return 'blue'
  if (deg < 325) return 'purple'
  return 'pink'
}

function seeded(seed) {
  let a = (Number(seed) || 1) >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/**
 * Browsing order for one image: palettes whose lights and darks sit where the
 * image's do come sooner, and the rest of the order is the image's own, so no
 * two images open on the same first screen.
 */
export function orderForImage(palettes, specs, saved, seed) {
  const want = colorControls(specs).map(name => lightness(saved[name])).sort((a, b) => a - b)
  const random = seeded(seed)
  return palettes
    .map((palette) => {
      const have = paletteColors(palette).map(lightness).sort((a, b) => a - b)
      const off = want.reduce((sum, l, index) => sum + Math.abs(l - have[Math.min(index, have.length - 1)]), 0) / want.length
      return { palette, key: off + random() * 0.2 }
    })
    .sort((a, b) => a.key - b.key)
    .map(row => row.palette)
}

/** The main colors of a picture, most common first. */
export async function colorsOfPicture(url, count = 6) {
  const img = new Image()
  img.crossOrigin = 'anonymous'
  img.src = url
  await img.decode()
  const size = 48
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d', { willReadFrequently: true })
  ctx.drawImage(img, 0, 0, size, size)
  const { data } = ctx.getImageData(0, 0, size, size)
  const points = []
  for (let i = 0; i < data.length; i += 4) points.push([data[i], data[i + 1], data[i + 2]])

  // k-means, started from points spread through the picture.
  let centers = Array.from({ length: count }, (_, k) => [...points[Math.floor(((k + 0.5) * points.length) / count)]])
  let groups = []
  for (let round = 0; round < 10; round++) {
    groups = centers.map(() => [])
    for (const point of points) {
      let best = 0
      let bestD = Infinity
      centers.forEach((center, k) => {
        const d = (point[0] - center[0]) ** 2 + (point[1] - center[1]) ** 2 + (point[2] - center[2]) ** 2
        if (d < bestD) { bestD = d; best = k }
      })
      groups[best].push(point)
    }
    centers = centers.map((center, k) => (groups[k].length
      ? [0, 1, 2].map(ch => groups[k].reduce((sum, point) => sum + point[ch], 0) / groups[k].length)
      : center))
  }
  const hex = rgb => '#' + rgb.map(v => Math.round(v).toString(16).padStart(2, '0')).join('')
  const found = centers
    .map((center, k) => ({ hex: hex(center), weight: groups[k].length }))
    .filter(row => row.weight > 0)
    .sort((a, b) => b.weight - a.weight)
  // Near-duplicates fold into the more common one.
  const kept = []
  for (const row of found) {
    const a = hexToRgb(row.hex)
    if (kept.every(other => Math.hypot(...hexToRgb(other).map((v, ch) => v - a[ch])) > 0.09)) kept.push(row.hex)
  }
  return kept
}

/** Every way to take `size` of these colors, as bare palettes. */
export function combinations(colors, size) {
  const out = []
  const walk = (start, picked) => {
    if (picked.length === size) { out.push({ colors: [...picked] }); return }
    for (let i = start; i < colors.length; i++) walk(i + 1, [...picked, colors[i]])
  }
  if (colors.length >= size) walk(0, [])
  return out
}
