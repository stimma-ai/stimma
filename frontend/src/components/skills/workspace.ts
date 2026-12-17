import axios from 'axios'
import { getApiBase } from '../../apiConfig'

export interface Skill {
  key: string
  name: string
  description: string
  pack: string
  personal: boolean
  enabled: boolean
  testable: boolean
  other: string | null
  files_path: string | null
  edited: number | null
  original: string | null
  original_updated: boolean
}

export type Entry = { path: string; folder: boolean; size: number }
export type Tree = { files: Entry[]; undo: boolean; redo: boolean; version: string; edited: number }
export type Change = { op: 'move' | 'add' | 'write' | 'mkdir' | 'remove'; path: string; content?: string; dest?: string }
export type Thread = { id: number; name: string; quick: boolean; origin: boolean }

export const endpoint = () => getApiBase() + '/skills'
export const root = 'SKILL.md'
export const leaf = (path: string) => path.split('/').pop()!
export const parent = (path: string) => path.split('/').slice(0, -1).join('/')
export const join = (folder: string, name: string) => folder ? folder + '/' + name : name
export function base64(bytes: Uint8Array) {
  let binary = ''
  for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192))
  return btoa(binary)
}
export async function getFile(key: string, version: string, path: string) {
  const response = await axios.get(endpoint() + '/file', { params: { key, path, version }, responseType: 'arraybuffer' })
  return new Uint8Array(response.data)
}
export function imageType(path: string) {
  const ext = leaf(path).split('.').pop()?.toLowerCase()
  return ext === 'svg' ? 'image/svg+xml' : ext && ['png','jpeg','jpg','gif','webp','avif'].includes(ext) ? 'image/' + (ext === 'jpg' ? 'jpeg' : ext) : ''
}
export function treeRows(entries: Entry[], folded: Set<string>) {
  const groups = new Map<string, Entry[]>()
  for (const entry of entries) {
    const folder = parent(entry.path)
    if (!groups.has(folder)) groups.set(folder, [])
    groups.get(folder)!.push(entry)
  }
  const result: Entry[] = []
  function visit(folder: string) {
    const children = groups.get(folder) || []
    children.sort((a, b) => Number(b.path === root) - Number(a.path === root) ||
      Number(b.folder) - Number(a.folder) || a.path.localeCompare(b.path))
    for (const child of children) {
      result.push(child)
      if (child.folder && !folded.has(child.path)) visit(child.path)
    }
  }
  visit('')
  return result
}
