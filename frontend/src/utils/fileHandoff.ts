/**
 * Hand a file to the platform: open it in the system viewer, share it, or
 * print it. Each shell offers what it can; callers show only the actions that
 * resolve to true here.
 */
import { desktop } from '../desktop'
import { bytesToBase64, hasMobileFeature, isMobileShell, shareOnPhone } from '../desktop/mobileBridge'
import { mobileNative } from '../desktop/mobileNative'
import { checkMobileDownloadSize } from './mobileDownload'
import { systemCanView } from './systemViewable'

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

/** The system viewer: another app or Quick Look on phones, the default app on a computer, a new tab in a browser. */
export function canOpenFile(filename: string): boolean {
  if (desktop.kind === 'browser') return true
  if (isMobileShell() && !hasMobileFeature('openFile')) return false
  return systemCanView(filename)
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

export async function openFile(
  blob: Blob,
  filename: string,
  expectedGeneration?: number,
): Promise<void> {
  if (isMobileShell()) {
    checkMobileDownloadSize(blob.size, desktop.kind)
    await mobileNative('openFile', { filename, mime: mimeOf(filename, blob.type || undefined), base64: bytesToBase64(await bytesOf(blob)) })
    return
  }
  // A browser opens the file's own address instead (see FileActions).
  if (typeof expectedGeneration !== 'number' || !Number.isSafeInteger(expectedGeneration)) {
    throw new Error(`Couldn't open ${filename}.`)
  }
  const path = await desktop.cacheRemoteFile(filename, await bytesOf(blob), expectedGeneration)
  if (!path) throw new Error(`Couldn't open ${filename}.`)
  await desktop.openPath(path)
}

/** The phone's share sheet. A browser shares from the click itself (see FileActions). Resolves false when closed. */
export async function shareFile(blob: Blob, filename: string): Promise<boolean> {
  return await shareOnPhone(filename, await bytesOf(blob))
}

export async function printFile(blob: Blob, filename: string): Promise<void> {
  checkMobileDownloadSize(blob.size, desktop.kind)
  await mobileNative('printFile', { filename, mime: mimeOf(filename, blob.type || undefined), base64: bytesToBase64(await bytesOf(blob)) })
}
