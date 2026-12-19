// A version is one of these videos when its media carries the video's source
// as an internal companion file. That file never shows as a companion in the
// info panel.
export const PRODUCTION_SOURCE_FORMAT = 'production.source'

export function isProductionSidecar(sidecar: { format?: unknown } | null | undefined): boolean {
  return sidecar?.format === PRODUCTION_SOURCE_FORMAT
}

export function isProductionRevision(rev: { sidecars?: Array<Record<string, any>> } | null | undefined): boolean {
  const sidecars = rev?.sidecars
  return Array.isArray(sidecars) && sidecars.some(s => s?.format === PRODUCTION_SOURCE_FORMAT && s?.status === 'available')
}
