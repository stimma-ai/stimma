/**
 * Exporting many items into a folder, one file at a time.
 *
 * Each item is fetched and written as soon as it is ready, so nothing waits on
 * an archive. A few run at once; which folder and how it writes is the
 * caller's (see composables/useExportFolder.ts).
 */

/** A folder exports can be written into. An existing file is never replaced. */
export interface ExportFolder {
  /** What the folder is called in the app. */
  label: string
  /** Resolves the written path, or null where paths aren't known (browsers). */
  write(name: string, data: Blob): Promise<string | null>
  /** Unpack an archive, keeping its folders. Resolves like `write`. */
  unpack(archive: Blob): Promise<string | null>
}

export interface FetchedExport {
  blob: Blob
  filename: string
  /** The item is a folder of files, sent as an archive to unpack. */
  isFolder: boolean
}

export interface FolderExportResult {
  exported: number
  /** Items that weren't exported, in order: retry these. */
  remaining: number[]
  stopped: boolean
  /** The folder couldn't be written to, which ended the export. */
  writeError: unknown
  firstPath: string | null
}

// Leaves some of the six connections a browser opens per host for the app.
const AT_ONCE = 3

export async function exportItemsToFolder({ ids, folder, fetchItem, signal, onProgress }: {
  ids: number[]
  folder: ExportFolder
  fetchItem: (id: number, signal: AbortSignal) => Promise<FetchedExport>
  signal: AbortSignal
  onProgress: (done: number) => void
}): Promise<FolderExportResult> {
  const exported = new Set<number>()
  const halt = new AbortController()
  const onStop = () => halt.abort()
  signal.addEventListener('abort', onStop)
  let next = 0
  let done = 0
  let writeError: unknown = null
  let firstPath: string | null = null

  async function worker(): Promise<void> {
    while (next < ids.length && !halt.signal.aborted) {
      const id = ids[next++]
      let file: FetchedExport
      try {
        file = await fetchItem(id, halt.signal)
      } catch (error) {
        if (halt.signal.aborted) return
        console.error(`[export] Item ${id} failed:`, error)
        onProgress(++done)
        continue
      }
      if (halt.signal.aborted) return
      try {
        const path = file.isFolder
          ? await folder.unpack(file.blob)
          : await folder.write(file.filename, file.blob)
        firstPath ??= path
        exported.add(id)
      } catch (error) {
        // A full disk or a missing folder fails every file after this one too.
        writeError ??= error
        halt.abort()
        return
      }
      onProgress(++done)
    }
  }

  try {
    await Promise.all(Array.from({ length: Math.min(AT_ONCE, ids.length) }, worker))
  } finally {
    signal.removeEventListener('abort', onStop)
  }
  return {
    exported: exported.size,
    remaining: ids.filter(id => !exported.has(id)),
    stopped: signal.aborted,
    writeError,
    firstPath,
  }
}

/** The name a download was sent with, in either Content-Disposition form. */
export function filenameFromDisposition(header: string | null | undefined, fallback: string): string {
  const encoded = header?.match(/filename\*=utf-8''([^;]+)/i)?.[1]
  if (encoded) {
    try { return decodeURIComponent(encoded) } catch { /* malformed: try the plain form */ }
  }
  return header?.match(/filename="([^"]+)"/)?.[1] ?? fallback
}
