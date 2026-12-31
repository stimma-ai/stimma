import type { EditorSave } from './editorSaves.ts'

interface InputItem {
  path: string
  filename: string
  hash?: string
  mediaId?: number
  width?: number
  height?: number
}

interface SavedMedia {
  id: number
  file_path: string
  file_hash: string
  width?: number
  height?: number
}

/** Adjustments made in the slot were made to the exact picture there. */
const ADJUSTMENTS = [
  '_originalPath', '_preprocessor', '_scale', '_paintLayerDataUrl', '_paintLayerPath',
  '_extendPadding', '_flip', '_crop',
]

/** The picture `mediaId` has become, through saves in the order they landed. */
function latest(mediaId: number, saves: readonly EditorSave[]): number {
  return saves.reduce((id, save) => (save.previousMediaId === id ? save.mediaId : id), mediaId)
}

/**
 * Tool inputs with each edited picture replaced by its edit, or null when none
 * of them held one. `current` is read again after loading, so a slot changed
 * meanwhile keeps its change. `fixed` marks slots that must keep their picture.
 * Rejects when an edited picture can't be loaded.
 */
export async function followEditorSaves<T extends InputItem>(
  current: () => readonly T[],
  saves: readonly EditorSave[],
  load: (mediaId: number) => Promise<SavedMedia>,
  fixed: (index: number) => boolean = () => false,
): Promise<T[] | null> {
  const next = (item: T, index: number) => {
    if (item?.mediaId == null || fixed(index)) return null
    if (ADJUSTMENTS.some(key => (item as Record<string, unknown>)[key])) return null
    const id = latest(item.mediaId, saves)
    return id === item.mediaId ? null : id
  }
  const wanted = new Set(current().map(next).filter((id): id is number => id != null))
  if (!wanted.size) return null
  const loaded = new Map(await Promise.all([...wanted].map(async id => [id, await load(id)] as const)))
  return current().map((item, index) => {
    const id = next(item, index)
    const media = id == null ? undefined : loaded.get(id)
    return media ? {
      mediaId: media.id,
      hash: media.file_hash,
      path: media.file_path,
      filename: media.file_path.split('/').pop() || item.filename,
      width: media.width,
      height: media.height,
    } as T : item
  })
}
