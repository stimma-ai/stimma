/**
 * Helpers for prints (program-backed images that re-render
 * cleanly at arbitrary DPI or pixel dimensions).
 */

export const SCALABLE_SOURCE_FORMAT = 'scalable_image.source'
// A print edited in the image editor: carries its print's controls summary.
export const SCALABLE_EDITS_FORMAT = 'scalable_image.edits'
export const SCALABLE_INTERNAL_PREFIX = 'scalable_image.'

export const SCALABLE_DPI_PRESETS = [72, 150, 300, 600]
export const SCALABLE_MAX_EDGE = 16384
export const SCALABLE_WEBP_MAX_EDGE = 16383
export const SCALABLE_MAX_PIXELS = 100_000_000
export const SCALABLE_MIN_EDGE = 16

export function maxEdgeForFormat(format) {
  return String(format || '').toLowerCase() === 'webp' ? SCALABLE_WEBP_MAX_EDGE : SCALABLE_MAX_EDGE
}

export function isScalableInternalSidecar(sidecar) {
  return typeof sidecar?.format === 'string' && sidecar.format.startsWith(SCALABLE_INTERNAL_PREFIX)
}

/**
 * A print's source summary: its own, or for a print edited in the image
 * editor, its print's (the edits replay over whatever the print draws).
 */
export function getScalableSource(item) {
  const sidecars = item?.sidecars
  if (!Array.isArray(sidecars)) return null
  const available = format => sidecars.find(s => s?.format === format && s?.status === 'available')
  return available(SCALABLE_SOURCE_FORMAT) || available(SCALABLE_EDITS_FORMAT) || null
}

export function isScalableImage(item) {
  return Boolean(getScalableSource(item))
}

function formatInches(val) {
  const rounded = Math.round(val * 100) / 100
  return Number.isInteger(rounded) ? String(rounded) : String(rounded).replace(/\.?0+$/, '')
}

export function formatPhysicalSize(source) {
  if (!source?.physical) return ''
  const w = Number(source.document_width)
  const h = Number(source.document_height)
  const inch = Number(source.inch) || 72
  if (!(w > 0 && h > 0 && inch > 0)) return ''
  return `${formatInches(w / inch)} × ${formatInches(h / inch)} in`
}

function pxRound(v) {
  return Math.max(1, Math.floor(v + 0.5))
}

/**
 * Predict exact output pixel dimensions matching the backend render engine.
 */
export function computeScalableDimensions(source, { mode, dpi, scale, customWidth, baseWidth, baseHeight }) {
  const docW = Number(source?.document_width) || Number(baseWidth) || 1024
  const docH = Number(source?.document_height) || Number(baseHeight) || 1024
  const inch = Number(source?.inch) || 72
  const aspect = docH / docW

  if (mode === 'dpi' && Number(dpi) > 0) {
    const density = Number(dpi) / inch
    return {
      width: pxRound(docW * density),
      height: pxRound(docH * density),
      dpi: Number(dpi),
    }
  }

  if (mode === 'custom') {
    const rawW = Number(customWidth)
    if (!Number.isFinite(rawW) || rawW <= 0) {
      return { width: 0, height: 0, dpi: null }
    }
    const w = Math.round(rawW)
    return {
      width: w,
      height: Math.max(1, Math.round(w * aspect)),
      dpi: source?.physical ? (w / docW) * inch : null,
    }
  }

  const mult = Number(scale) > 0 ? Number(scale) : 1
  const refW = Number(baseWidth) || Math.round(docW)
  const w = Math.max(1, Math.round(refW * mult))
  const h = Math.max(1, Math.round(w * aspect))
  return {
    width: w,
    height: h,
    dpi: source?.physical ? (w / docW) * inch : null,
  }
}

/**
 * Validate computed export dimensions against backend limits (16..maxEdge, <=100 MP).
 */
export function validateScalableExportSize(width, height, { format = 'png' } = {}) {
  const w = Number(width)
  const h = Number(height)
  const maxEdge = maxEdgeForFormat(format)
  if (!Number.isFinite(w) || !Number.isFinite(h) || w < SCALABLE_MIN_EDGE || h < 1) {
    return { valid: false, error: `Minimum width is ${SCALABLE_MIN_EDGE} px.` }
  }
  if (w > maxEdge || h > maxEdge) {
    return {
      valid: false,
      error: `Exceeds the ${maxEdge.toLocaleString()} px max edge (${w.toLocaleString()} × ${h.toLocaleString()} px).`,
    }
  }
  const pixels = w * h
  if (pixels > SCALABLE_MAX_PIXELS) {
    const mp = (pixels / 1_000_000).toFixed(1)
    return {
      valid: false,
      error: `Exceeds the 100 MP export limit (${mp} MP). Pick a lower resolution or custom width.`,
    }
  }
  return { valid: true, error: '' }
}

/**
 * Pick the highest valid default preset for a print.
 */
export function pickDefaultScalableSizeMode(source, { baseWidth, baseHeight, format = 'png' } = {}) {
  if (source?.physical) {
    const preferred = [300, 150, 72]
    for (const dpi of preferred) {
      const dims = computeScalableDimensions(source, { mode: 'dpi', dpi, baseWidth, baseHeight })
      if (validateScalableExportSize(dims.width, dims.height, { format }).valid) {
        return String(dpi)
      }
    }
    return 'custom'
  }
  const dims = computeScalableDimensions(source, { mode: 'scale', scale: 1, baseWidth, baseHeight })
  return validateScalableExportSize(dims.width, dims.height, { format }).valid ? '1x' : 'custom'
}
