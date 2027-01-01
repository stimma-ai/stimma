/**
 * The folder several items export into.
 *
 * Desktop shells write through the shell. Browsers that have a folder picker
 * (Chrome and Edge, over https or localhost) write through the handle it
 * returns; the others only download. Each profile keeps its last folder.
 */

import axios from 'axios'
import { unzipSync } from 'fflate'
import { getApiBase } from '../apiConfig'
import { desktop } from '../desktop'
import { exportPathSegments, uniqueNameCandidates } from '../desktop/exportPaths'
import { getBlob, putBlob } from '../utils/blobStorage'
import { exportItemsToFolder, filenameFromDisposition, type ExportFolder } from '../utils/folderExport'
import { FIRST_FOLDER, revealAction, type ExportMediaCategory } from './useExportDestination'
import { getCurrentProfileId } from './useProfile'
import { addProgressToast, addToast } from './useToasts'

/** The parts of the File System Access API that TypeScript's DOM library leaves out. */
type WritableHandle = FileSystemDirectoryHandle & {
  requestPermission(options: { mode: 'readwrite' }): Promise<PermissionState>
}
type PickerWindow = Window & {
  showDirectoryPicker?: (options: { id: string; mode: 'readwrite'; startIn: string }) => Promise<WritableHandle>
}

/** A folder to offer. `open` readies it for writing; call it from a click. */
export interface ExportFolderChoice {
  label: string
  title: string
  open(): Promise<ExportFolder | null>
}

export function canExportToFolder(): boolean {
  if (desktop.kind === 'electron') return true
  return desktop.kind === 'browser' && typeof (window as PickerWindow).showDirectoryPicker === 'function'
}

function folderKey(): string {
  return `stimma:export-folder:${getCurrentProfileId() ?? 'default'}`
}

function archiveEntries(zip: Uint8Array): Array<[string[], Uint8Array]> {
  return Object.entries(unzipSync(zip))
    .filter(([name]) => !name.endsWith('/'))
    .map(([name, data]) => [exportPathSegments(name), data])
}

async function bytesOf(blob: Blob): Promise<Uint8Array> {
  return new Uint8Array(await blob.arrayBuffer())
}

// --- Desktop shells -----------------------------------------------------------

function shellFolder(path: string): ExportFolderChoice {
  const parts = path.split(/[\\/]+/).filter(Boolean)
  const folder: ExportFolder = {
    label: parts.at(-1) ?? path,
    write: async (name, data) => desktop.writeExportFileIn(path, name, await bytesOf(data)),
    async unpack(archive) {
      // One new folder per top-level name, so a second export doesn't mix into the first.
      const made = new Map<string, string>()
      let first: string | null = null
      for (const [segments, data] of archiveEntries(await bytesOf(archive))) {
        const [top, ...rest] = segments
        if (rest.length === 0) {
          const written = await desktop.writeExportFileIn(path, top, data)
          first ??= written
          continue
        }
        if (!made.has(top)) made.set(top, await desktop.makeExportFolder(path, top))
        await desktop.writeExportFileIn(made.get(top)!, rest.join('/'), data)
        first ??= made.get(top)!
      }
      return first
    },
  }
  return { label: parts.slice(-2).join(' / ') || path, title: path, open: async () => folder }
}

// --- Browsers -----------------------------------------------------------------

async function isMissing(lookup: Promise<unknown>): Promise<boolean> {
  try {
    await lookup
    return false
  } catch (error) {
    if ((error as DOMException).name === 'NotFoundError') return true
    // The name belongs to a folder where a file was asked for, or the reverse.
    if ((error as DOMException).name === 'TypeMismatchError') return false
    throw error
  }
}

function browserFolder(root: WritableHandle): ExportFolderChoice {
  // The browser has no "create only if new", so names are claimed one at a
  // time, across exports and tabs.
  function claim<T>(parent: FileSystemDirectoryHandle, name: string, isFolder: boolean, create: (free: string) => Promise<T>): Promise<T> {
    return navigator.locks.request('stimma-export-name', async () => {
      for (const candidate of uniqueNameCandidates(name, isFolder)) {
        if (await isMissing(isFolder ? parent.getDirectoryHandle(candidate) : parent.getFileHandle(candidate))) {
          return create(candidate)
        }
      }
      throw new Error('No free name for this export')
    }) as Promise<T>
  }

  async function writeIn(parent: FileSystemDirectoryHandle, name: string, data: Blob | Uint8Array): Promise<void> {
    const file = await claim(parent, name, false, free => parent.getFileHandle(free, { create: true }))
    try {
      const out = await file.createWritable()
      await out.write(data as FileSystemWriteChunkType)
      await out.close()
    } catch (error) {
      // Claiming the name left an empty file.
      await parent.removeEntry(file.name).catch(() => {})
      throw error
    }
  }

  const folder: ExportFolder = {
    label: root.name,
    async write(name, data) {
      await writeIn(root, name, data)
      return null
    },
    async unpack(archive) {
      const made = new Map<string, FileSystemDirectoryHandle>()
      for (const [segments, data] of archiveEntries(await bytesOf(archive))) {
        let parent: FileSystemDirectoryHandle = root
        const [top, ...inner] = segments.slice(0, -1)
        if (top !== undefined) {
          if (!made.has(top)) made.set(top, await claim(root, top, true, free => root.getDirectoryHandle(free, { create: true })))
          parent = made.get(top)!
          for (const name of inner) parent = await parent.getDirectoryHandle(name, { create: true })
        }
        await writeIn(parent, segments.at(-1)!, data)
      }
      return null
    },
  }
  return {
    label: root.name,
    title: root.name,
    open: async () => (await root.requestPermission({ mode: 'readwrite' })) === 'granted' ? folder : null,
  }
}

// --- Choosing -----------------------------------------------------------------

/** The folder this profile last exported to, if it can still be used. */
export async function lastExportFolder(): Promise<ExportFolderChoice | null> {
  if (desktop.kind === 'electron') {
    const path = localStorage.getItem(folderKey())
    return path && await desktop.canUseExportFolder(path) ? shellFolder(path) : null
  }
  if (!canExportToFolder()) return null
  const handle = await getBlob<WritableHandle>(folderKey())
  return handle ? browserFolder(handle) : null
}

/** Ask for a folder. Resolves null when the picker is closed without one. */
export async function chooseExportFolder(category: ExportMediaCategory): Promise<ExportFolderChoice | null> {
  const key = folderKey()
  const startIn = FIRST_FOLDER[category]
  if (desktop.kind === 'electron') {
    const defaultPath = localStorage.getItem(key) ?? (await desktop.knownFolder(startIn)) ?? undefined
    const path = await desktop.pickExportFolder({ defaultPath })
    if (!path) return null
    localStorage.setItem(key, path)
    return shellFolder(path)
  }
  let handle: WritableHandle
  try {
    handle = await (window as PickerWindow).showDirectoryPicker!({ id: 'stimma-export', mode: 'readwrite', startIn })
  } catch (error) {
    if ((error as DOMException).name === 'AbortError') return null
    throw error
  }
  // Only remembering it can fail here; this export still has the folder.
  await putBlob(key, handle).catch(error => console.warn('[export] Could not remember the folder:', error))
  return browserFolder(handle)
}

// --- Exporting ----------------------------------------------------------------

/**
 * Export items into a folder in the background, with its progress in a toast.
 * `options` is the body of POST /media/export.
 */
export async function startFolderExport({ items, options, folder, profileId = getCurrentProfileId() }: {
  items: Array<{ id: number; file_format?: string }>
  options: Record<string, unknown>
  folder: ExportFolder
  /** The window can switch profiles while this runs, or before a retry. */
  profileId?: string | null
}): Promise<void> {
  const url = `${getApiBase()}/media/export`
  const formats = new Map(items.map(item => [item.id, item.file_format?.toLowerCase()]))
  const total = items.length
  const stop = new AbortController()
  const toast = addProgressToast(`Exporting ${total} to ${folder.label}`, { label: 'Stop', onClick: () => stop.abort() })

  const result = await exportItemsToFolder({
    ids: items.map(item => item.id),
    folder,
    signal: stop.signal,
    onProgress: done => toast.update(`Exporting ${done} of ${total} to ${folder.label}`, (done / total) * 100),
    async fetchItem(id, signal) {
      const response = await axios.post(url, { media_ids: [id], options }, {
        responseType: 'blob', signal, profileId,
      } as Parameters<typeof axios.post>[2])
      return {
        blob: response.data,
        filename: filenameFromDisposition(response.headers['content-disposition'], `export-${id}`),
        isFolder: String(response.headers['content-type']).startsWith('application/zip') && formats.get(id) !== 'zip',
      }
    },
  })
  toast.close()

  const reveal = revealAction(result.firstPath)
  const count = `${result.exported} of ${total}`
  if (result.stopped) {
    addToast(`Stopped. Exported ${count} to ${folder.label}`, 'info', 6000, reveal)
    return
  }
  if (result.remaining.length === 0) {
    addToast(`Exported ${total} ${total === 1 ? 'item' : 'items'} to ${folder.label}`, 'success', 6000, reveal)
    return
  }
  if (result.writeError) console.error('[export] Could not write to the folder:', result.writeError)
  const left = new Set(result.remaining)
  addToast(
    result.writeError
      ? `Couldn't save to ${folder.label}. Exported ${count}`
      : `Exported ${count} to ${folder.label}`,
    result.writeError ? 'error' : 'warning',
    0,
    {
      label: `Retry ${left.size}`,
      onClick: () => { void startFolderExport({ items: items.filter(item => left.has(item.id)), options, folder, profileId }) },
    },
    undefined,
    true,
  )
}
