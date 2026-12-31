import type { Point } from '../ported/geometry'

export type SelectionBrushMode = 'add' | 'subtract'

/**
 * Paint one brush segment into an RGBA selection-mask region.
 *
 * The tip is solid to its full radius, with one antialiased pixel just outside
 * it, so passes that only just meet have no half-covered seam between them:
 * whatever the live overlay washed over is selected when the pointer lifts. A
 * tip that faded inside its radius left unselected slivers between passes that
 * overlapped on screen.
 *
 * Selection coverage is a set operation, not paint opacity: add keeps the
 * greatest coverage and subtract keeps the least remaining coverage. Both
 * operations are therefore idempotent when the brush crosses the same pixels.
 */
export function applySelectionBrushSegment(
  pixels: Uint8ClampedArray,
  width: number,
  height: number,
  from: Point | null,
  to: Point,
  radius: number,
  mode: SelectionBrushMode,
): void {
  if (radius <= 0 || width <= 0 || height <= 0) return

  const start = from ?? to
  const dx = to.x - start.x
  const dy = to.y - start.y
  const lengthSquared = dx * dx + dy * dy

  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const pixelX = x + 0.5
      const pixelY = y + 0.5
      const projection = lengthSquared === 0
        ? 0
        : Math.min(1, Math.max(
          0,
          ((pixelX - start.x) * dx + (pixelY - start.y) * dy) / lengthSquared,
        ))
      const nearestX = start.x + dx * projection
      const nearestY = start.y + dy * projection
      const distance = Math.hypot(pixelX - nearestX, pixelY - nearestY)
      const coverage = Math.round(255 * Math.min(1, radius + 1 - distance))
      if (coverage <= 0) continue

      const alphaOffset = (y * width + x) * 4 + 3
      const previous = pixels[alphaOffset]
      const next = mode === 'subtract'
        ? Math.min(previous, 255 - coverage)
        : Math.max(previous, coverage)
      pixels[alphaOffset - 3] = 255
      pixels[alphaOffset - 2] = 255
      pixels[alphaOffset - 1] = 255
      pixels[alphaOffset] = next
    }
  }
}

/** Paint one brush segment, in canvas pixels, touching only the area under it. */
export function paintSelectionBrushSegment(
  ctx: CanvasRenderingContext2D,
  from: Point | null,
  to: Point,
  radius: number,
  mode: SelectionBrushMode,
): void {
  if (radius <= 0) return
  const start = from ?? to
  const reach = radius + 1
  const minX = Math.max(0, Math.floor(Math.min(start.x, to.x) - reach))
  const minY = Math.max(0, Math.floor(Math.min(start.y, to.y) - reach))
  const maxX = Math.min(ctx.canvas.width, Math.ceil(Math.max(start.x, to.x) + reach))
  const maxY = Math.min(ctx.canvas.height, Math.ceil(Math.max(start.y, to.y) + reach))
  const width = maxX - minX
  const height = maxY - minY
  if (width <= 0 || height <= 0) return

  const region = ctx.getImageData(minX, minY, width, height)
  applySelectionBrushSegment(
    region.data,
    width,
    height,
    from ? { x: from.x - minX, y: from.y - minY } : null,
    { x: to.x - minX, y: to.y - minY },
    radius,
    mode,
  )
  ctx.putImageData(region, minX, minY)
}

/** Combine a finished stroke's coverage with a mask, by the same max/min rule. */
export function combineSelectionBrushCoverage(
  pixels: Uint8ClampedArray,
  coverage: Uint8ClampedArray,
  mode: SelectionBrushMode,
): void {
  for (let index = 0; index < pixels.length; index += 4) {
    const alpha = coverage[index + 3]
    if (!alpha) continue
    pixels[index] = 255
    pixels[index + 1] = 255
    pixels[index + 2] = 255
    pixels[index + 3] = mode === 'subtract'
      ? Math.min(pixels[index + 3], 255 - alpha)
      : Math.max(pixels[index + 3], alpha)
  }
}

/**
 * Find the slivers a finished stroke left between passes: gaps too thin to see
 * in the live overlay, which the ants would still outline as specks. For a
 * subtracting stroke the same slivers are leftover selection, not gaps.
 *
 * Returns the pixel indices to treat as covered by the stroke. Only slivers
 * that border the stroke count, so fine detail elsewhere in the selection is
 * untouched, and `maxThickness` stays well under the smallest brush so a
 * deliberate dab always survives.
 *
 * `openEdges` says which sides of the region continue into more image; a
 * sliver running off one of those is not enclosed.
 */
export function findSelectionBrushSlivers(
  mask: Uint8ClampedArray,
  stroke: Uint8ClampedArray,
  width: number,
  height: number,
  mode: SelectionBrushMode,
  maxThickness: number,
  openEdges: { left: boolean; top: boolean; right: boolean; bottom: boolean },
): number[] {
  const missed = (index: number) =>
    (mask[index * 4 + 3] > 128) === (mode === 'subtract')
  const seen = new Uint8Array(width * height)
  const slivers: number[] = []

  for (let seed = 0; seed < seen.length; seed++) {
    if (seen[seed] || !missed(seed)) continue
    seen[seed] = 1
    const stack = [seed]
    // The antialiased rim closes with the sliver, or it would leave a dent.
    let pixels: number[] = []
    let area = 0
    let perimeter = 0
    let enclosed = true
    let bordersStroke = false

    const visit = (index: number) => {
      if (missed(index)) {
        if (!seen[index]) { seen[index] = 1; stack.push(index) }
        return
      }
      perimeter++
      if (stroke[index * 4 + 3] > 128) bordersStroke = true
      if (enclosed) pixels.push(index)
    }

    while (stack.length) {
      const index = stack.pop()!
      const x = index % width
      const y = (index - x) / width
      area++
      if (enclosed) pixels.push(index)
      // The image's own border encloses a sliver the way coverage does.
      const step = (inside: boolean, next: number, open: boolean) => {
        if (inside) visit(next)
        else if (open) enclosed = false
        else perimeter++
      }
      step(x > 0, index - 1, openEdges.left)
      step(x < width - 1, index + 1, openEdges.right)
      step(y > 0, index - width, openEdges.top)
      step(y < height - 1, index + width, openEdges.bottom)
      if (!enclosed) pixels = []
    }

    // Twice area over perimeter is a strip's width, and half a square's side.
    if (enclosed && bordersStroke && 2 * area < maxThickness * perimeter) {
      for (const index of pixels) slivers.push(index)
    }
  }
  return slivers
}
