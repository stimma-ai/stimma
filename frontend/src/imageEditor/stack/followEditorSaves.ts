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

/**
 * Tool inputs with each edited picture replaced by its edit, or null when none
 * of them held one. `current` is read again after loading, so a slot changed
 * meanwhile keeps its change.
 */
export async function followEditorSaves<T extends InputItem>(
  current: () => readonly T[],
  saves: readonly EditorSave[],
  load: (mediaId: number) => Promise<SavedMedia | null>,
): Promise<T[] | null> {
  const next = new Map<number, number>()
  for (const save of saves) if (save.previousMediaId != null) next.set(save.previousMediaId, save.mediaId)
  const moves = (item: T) => item?.mediaId != null && next.has(item.mediaId)
    && !ADJUSTMENTS.some(key => (item as Record<string, unknown>)[key])
  const wanted = new Set(current().filter(moves).map(item => next.get(item.mediaId!)!))
  if (!wanted.size) return null
  const loaded = new Map<number, SavedMedia>()
  await Promise.all([...wanted].map(async (id) => {
    const media = await load(id).catch(() => null)
    if (media) loaded.set(id, media)
  }))
  if (!loaded.size) return null
  return current().map((item) => {
    const media = moves(item) ? loaded.get(next.get(item.mediaId!)!) : undefined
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
