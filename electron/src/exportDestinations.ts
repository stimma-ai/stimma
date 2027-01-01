/**
 * Export writes outside Downloads. The renderer may only write where the user
 * pointed a native picker: the exact file chosen in a Save panel, or anything
 * inside a folder chosen in a folder picker. Folders stay chosen after a
 * restart, so the export dialog can offer the last one again.
 */

import fs from 'node:fs'
import path from 'node:path'

const grantedFiles = new Set<string>()
/** Each chosen folder, with where it really was when it was chosen. */
const grantedFolders = new Map<string, string>()
const MAX_REMEMBERED_FOLDERS = 20
let rememberedFoldersFile: string | null = null

/** Restore the folders chosen in earlier sessions. */
export function loadGrantedFolders(dataDir: string): void {
  rememberedFoldersFile = path.join(dataDir, 'export-folders.json')
  grantedFolders.clear()
  try {
    const folders = JSON.parse(fs.readFileSync(rememberedFoldersFile, 'utf8'))?.folders
    for (const [folder, real] of Object.entries(folders ?? {})) {
      if (typeof real === 'string' && path.isAbsolute(folder)) grantedFolders.set(folder, real)
    }
  } catch {
    // None yet, or unreadable: the user picks again.
  }
}

export function grantFile(filePath: string): void {
  grantedFiles.add(path.resolve(filePath))
}

export function grantFolder(folderPath: string): void {
  const resolved = path.resolve(folderPath)
  // Re-added last, so the oldest choices are the ones forgotten.
  grantedFolders.delete(resolved)
  grantedFolders.set(resolved, fs.realpathSync(resolved))
  if (!rememberedFoldersFile) return
  const tmp = rememberedFoldersFile + '.tmp'
  try {
    fs.writeFileSync(tmp, JSON.stringify({ folders: Object.fromEntries([...grantedFolders].slice(-MAX_REMEMBERED_FOLDERS)) }, null, 2))
    fs.renameSync(tmp, rememberedFoldersFile)
  } catch {
    // Best effort: the folder still works for this session.
  }
}

/** Whether exports can go to this folder without picking it again: it is still there, and still the same one. */
export async function canUseFolder(folderPath: string): Promise<boolean> {
  try {
    const folder = path.resolve(folderPath)
    if (grantedFolders.get(folder) !== await fs.promises.realpath(folder)) return false
    await fs.promises.access(folder, fs.constants.W_OK)
    return (await fs.promises.stat(folder)).isDirectory()
  } catch {
    return false
  }
}

function isInside(folder: string, target: string): boolean {
  const relative = path.relative(folder, target)
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative))
}

export function requireGrantedFile(target: string): string {
  const resolved = path.resolve(target)
  // A chosen folder isn't enough: this write replaces what is there.
  if (grantedFiles.has(resolved)) return resolved
  throw new Error('That location was not chosen for export')
}

export function requireGrantedFolder(target: string): string {
  const resolved = path.resolve(target)
  for (const folder of grantedFolders.keys()) {
    if (isInside(folder, resolved)) return resolved
  }
  throw new Error('That folder was not chosen for export')
}

/** Split an archive entry name into safe segments, or throw. */
export function exportPathSegments(relativePath: string): string[] {
  const segments = relativePath.split(/[\\/]+/).filter(segment => segment.length > 0)
  if (segments.length === 0) throw new Error('Empty export file name')
  if (/^[\\/]/.test(relativePath) || /^[A-Za-z]:/.test(relativePath)) {
    throw new Error('Export file name must be relative')
  }
  if (segments.some(segment => segment === '.' || segment === '..')) {
    throw new Error('Export file name leaves its folder')
  }
  return segments
}

function* nameCandidates(name: string, isFolder: boolean): Generator<string> {
  yield name
  const lastDot = isFolder ? -1 : name.lastIndexOf('.')
  const stem = lastDot > 0 ? name.slice(0, lastDot) : name
  const ext = lastDot > 0 ? name.slice(lastDot) : ''
  for (let n = 1; n < 1000; n++) yield `${stem} (${n})${ext}`
  yield `${stem}-${Date.now()}${ext}`
}

/**
 * Create `name` in `folder`, or "name (N)" when it is taken. Creating is what
 * claims the name, so files exported at the same time can't replace each other.
 */
async function createUnique(
  folder: string, name: string, isFolder: boolean, create: (target: string) => Promise<void>,
): Promise<string> {
  for (const candidate of nameCandidates(name, isFolder)) {
    const target = path.join(folder, candidate)
    try {
      await create(target)
      return target
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
    }
  }
  throw new Error('No free name for this export')
}

export function writeNewFile(folder: string, name: string, data: Uint8Array): Promise<string> {
  return createUnique(folder, name, false, async target => {
    const file = await fs.promises.open(target, 'wx')
    try {
      await file.writeFile(data)
    } catch (error) {
      await file.close()
      await fs.promises.rm(target, { force: true })
      throw error
    }
    await file.close()
  })
}

export function makeNewFolder(parent: string, name: string): Promise<string> {
  return createUnique(parent, name, true, target => fs.promises.mkdir(target))
}
