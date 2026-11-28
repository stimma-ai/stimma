/**
 * Files handed to the operating system's default app: documents, pictures,
 * sound and video only. Agents write arbitrary files, and the system would
 * run a program or script (exe, bat, sh, html, svg) instead of showing it.
 */
const SYSTEM_VIEWABLE = new Set([
  'pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp', 'avif', 'heic', 'heif', 'bmp', 'tif', 'tiff',
  'mp4', 'mov', 'm4v', 'webm', 'mkv', 'mp3', 'wav', 'm4a', 'aac', 'flac', 'ogg',
  'txt', 'md', 'csv', 'json',
])

export function systemCanView(filename: string): boolean {
  return SYSTEM_VIEWABLE.has(filename.split('.').pop()?.toLowerCase() ?? '')
}
