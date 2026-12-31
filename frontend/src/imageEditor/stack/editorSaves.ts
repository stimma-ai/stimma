/**
 * Saves the open editors make on their own, for whoever needs the picture the
 * editor shows rather than the one its last save left behind.
 *
 * Leaving the editor saves in the background. A tool handed the picture in
 * that window, or while an editor still holds edits, would run on the one
 * before them.
 */
import { dirtyEditorAssets, isEditorDirty } from './editorDirtyState.ts'

/**
 * One save: the Media it edited, and the Media the Asset shows now. The first
 * is null when the Asset had moved on to some other picture.
 */
export interface EditorSave {
  previousMediaId: number | null
  mediaId: number
}

type Save = () => Promise<EditorSave | null>

const editors = new Map<string, Save>()
const inFlight = new Map<string, Set<Promise<EditorSave | null>>>()

/** Let others ask this open editor to save. Returns the unregister function. */
export function registerEditor(assetId: string | number, save: Save): () => void {
  const key = String(assetId)
  editors.set(key, save)
  return () => { if (editors.get(key) === save) editors.delete(key) }
}

/** Follow a save to its end. It outlives the editor that started it. */
export function trackEditorSave(
  assetId: string | number,
  save: Promise<EditorSave | null>,
): Promise<EditorSave | null> {
  const key = String(assetId)
  const saves = inFlight.get(key) ?? new Set()
  inFlight.set(key, saves.add(save))
  const done = () => {
    saves.delete(save)
    if (!saves.size && inFlight.get(key) === saves) inFlight.delete(key)
  }
  save.then(done, done)
  return save
}

export function hasPendingEditorSaves(): boolean {
  return inFlight.size > 0 || dirtyEditorAssets.value.size > 0
}

/**
 * Finish the pending saves of these Assets and say what each one replaced.
 * A save that fails or is declined leaves its Asset out: its edits stay in the
 * editor, which reports them.
 */
export async function settleEditorEdits(
  assetIds: Iterable<string | number | null | undefined>,
): Promise<EditorSave[]> {
  const keys = new Set([...assetIds].filter(id => id != null).map(String))
  const settled = await Promise.all([...keys].map(async (key) => {
    const saves: Array<EditorSave | null | undefined> = await Promise.all(
      [...inFlight.get(key) ?? []].map(save => save.catch(() => null)),
    )
    if (isEditorDirty(key)) saves.push(await editors.get(key)?.().catch(() => null))
    const made = saves.filter((save): save is EditorSave => !!save)
    const latest = made[made.length - 1]
    // Whatever was current before any of them is now the last one's picture.
    return made.map(save => ({ previousMediaId: save.previousMediaId, mediaId: latest.mediaId }))
  }))
  return settled.flat()
}
