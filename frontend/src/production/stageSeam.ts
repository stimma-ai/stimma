// What the chat's split view needs to show a video as its timeline: whether
// the viewed version is one, and a handle on the editor for the Space key.
import { computed, ref, watch } from 'vue'
import { productionsEnabled } from './useExperimentalProductions'
import { isProductionRevision } from './detect'
import { hasEdits } from './edits'
import { sessionFor, sessionKey } from './session'
import { isVideo } from '../utils/mediaTypes'

export function useProductionHero(
  revision: () => { media_id: number; file_format?: string; sidecars?: Array<Record<string, any>> } | null | undefined,
  assetId: () => number | null,
  /** The media of every version there is. */
  known: () => number[] = () => [],
) {
  // A plain clip plays as it always did until Edit is pressed on it.
  const plainVideo = computed(() => {
    const rev = revision()
    return productionsEnabled.value && !!rev && assetId() != null && isVideo({ file_format: rev.file_format || '' } as any) && !isProductionRevision(rev)
  })
  const session = computed(() => (plainVideo.value ? sessionFor(sessionKey(assetId(), revision()!.media_id)) : null))
  const editingPlain = computed(() => !!session.value && (session.value.editing || hasEdits(session.value.draft)))
  const production = computed(() => (productionsEnabled.value && isProductionRevision(revision())) || editingPlain.value)
  /** Any video can be given a name here. */
  const isNamed = computed(() => assetId() != null && (production.value || plainVideo.value))
  const canEdit = computed(() => plainVideo.value && !editingPlain.value)
  function startEditing() { if (session.value) session.value.editing = true }
  const productionRef = ref<{ togglePlayback: () => void; savedMedia: () => Promise<number | null>; goesOn: (mediaId: number, before: number | undefined) => boolean; saving: () => Promise<{ media_id: number } | null> | null } | null>(null)
  /** The place in the header for the editor's buttons. */
  const productionActions = ref<HTMLElement | null>(null)
  /** The media that is what is on screen as it is asked for, saved first where it is not; null when it could not be. */
  const savedMedia = async (): Promise<number | null> => await productionRef.value?.savedMedia() ?? null
  // The editor stays as it is, focus and all, when the version that comes into view is the one it saved; for any other a new one is built.
  const productionKey = ref(0)
  watch(() => [revision()?.media_id, assetId(), known()] as const, async ([id, asset], [before, was, seen]) => {
    const editor = productionRef.value
    if (id === before || (id != null && editor?.goesOn(id, before))) return
    // One nobody knew of, while a version is being saved, is most likely that one, heard of before the answer: which it is, the answer says.
    const saving = id != null && asset === was && !seen.includes(id) && editor?.saving()
    if (saving && ((await saving)?.media_id === id || revision()?.media_id !== id)) return
    productionKey.value++
  })
  return { savedMedia, productionKey, production, productionRef, productionActions, canEdit, isNamed, startEditing }
}
