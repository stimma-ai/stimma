/**
 * Hand a file to the platform: open it in the system viewer, share it, or
 * print it. Each shell offers what it can; callers show only the actions that
 * resolve to true here.
 */
import { desktop } from '../desktop'
import { bytesToBase64, hasMobileFeature, isMobileShell, shareOnPhone } from '../desktop/mobileBridge'
import { mobileNative } from '../desktop/mobileNative'
import { checkMobileDownloadSize } from './mobileDownload'

/** Files the phones' system print dialog takes as they are. */
const PRINTABLE = /^application\/pdf$/

function mimeOf(filename: string, mime?: string): string {
  if (mime) return mime
  const ext = filename.split('.').pop()?.toLowerCase()
  return ext === 'pdf' ? 'application/pdf'
    : ext === 'png' ? 'image/png'
      : ext === 'jpg' || ext === 'jpeg' ? 'image/jpeg'
        : ext === 'webp' ? 'image/webp'
          : 'application/octet-stream'
}

/** The system viewer: Files/Quick Look on phones, the default app on a computer, a new tab in a browser. */
export function canOpenFile(): boolean {
  if (isMobileShell()) return hasMobileFeature('openFile')
  return true
}

export function canShareFile(file?: File): boolean {
  if (isMobileShell()) return true
  if (desktop.kind !== 'browser') return false
  if (typeof navigator === 'undefined' || typeof navigator.canShare !== 'function') return false
  return file ? navigator.canShare({ files: [file] }) : true
}

/** Printing straight from Stimma. Computers and browsers print from the opened file instead. */
export function canPrintFile(filename: string, mime?: string): boolean {
  return isMobileShell() && hasMobileFeature('printFile') && PRINTABLE.test(mimeOf(filename, mime))
}

async function bytesOf(blob: Blob): Promise<Uint8Array> {
  return new Uint8Array(await blob.arrayBuffer())
}

export async function openFile(blob: Blob, filename: string): Promise<void> {
  if (isMobileShell()) {
    checkMobileDownloadSize(blob.size, desktop.kind)
    await mobileNative('openFile', { filename, mime: mimeOf(filename, blob.type || undefined), base64: bytesToBase64(await bytesOf(blob)) })
    return
  }
  if (desktop.kind !== 'browser') {
    const path = await desktop.cacheRemoteFile(filename, await bytesOf(blob))
    if (!path) throw new Error(`Couldn't open ${filename}.`)
    await desktop.openPath(path)
    return
  }
  const typed = blob.type ? blob : new Blob([blob], { type: mimeOf(filename) })
  const url = URL.createObjectURL(typed)
  window.open(url, '_blank', 'noopener')
  // The new tab has loaded the file by then; the URL is only a handle.
  setTimeout(() => URL.revokeObjectURL(url), 60000)
}

/** Resolves false when the person closes the share sheet. */
export async function shareFile(blob: Blob, filename: string): Promise<boolean> {
  if (isMobileShell()) return await shareOnPhone(filename, await bytesOf(blob))
  const file = new File([blob], filename, { type: blob.type || mimeOf(filename) })
  try {
    await navigator.share({ files: [file] })
    return true
  } catch (error) {
    if ((error as Error)?.name === 'AbortError') return false
    throw error
  }
}

export async function printFile(blob: Blob, filename: string): Promise<void> {
  checkMobileDownloadSize(blob.size, desktop.kind)
  await mobileNative('printFile', { filename, mime: mimeOf(filename, blob.type || undefined), base64: bytesToBase64(await bytesOf(blob)) })
}
