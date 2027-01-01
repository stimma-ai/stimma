import { addToast, reportActionError } from '../composables/useToasts.ts'
import { systemCanView } from './systemViewable.ts'

export const MOBILE_SHARE_LIMIT = 64 * 1024 * 1024

export function checkMobileDownloadSize(size: number, kind: string): void {
  if (['ios', 'android'].includes(kind) && size > MOBILE_SHARE_LIMIT) {
    throw new Error('This file exceeds the 64 MB phone export limit. Choose a smaller export or export it from Stimma on your computer.')
  }
}

/** Check before allocating an ArrayBuffer or the native bridge's JSON array. */
export async function saveDownloadBlob(blob: Blob, filename: string, bridge: {
  kind: string
  saveToDownloads: (filename: string, bytes: Uint8Array) => Promise<string | boolean>
  openPath?: (path: string) => Promise<void>
}): Promise<boolean> {
  checkMobileDownloadSize(blob.size, bridge.kind)
  const saved = await bridge.saveToDownloads(filename, new Uint8Array(await blob.arrayBuffer()))
  if (!saved) throw new Error('The file was not saved. Please try exporting again.')
  // A computer saves without a word otherwise; say where, and open it in one tap.
  if (typeof saved === 'string' && bridge.openPath && systemCanView(filename)) {
    const openPath = bridge.openPath
    addToast(`Saved ${filename} to Downloads`, 'success', 8000, { label: 'Open', opens: true, onClick: () => { openPath(saved).catch(error => reportActionError(`Couldn't open ${filename}.`, error)) } })
  }
  return true
}
