// What the chat's split view needs to show a video as its timeline: whether
// the viewed version is one, and a handle on the editor for the Space key.
import { computed, nextTick, ref, watch } from 'vue'
import { productionsEnabled } from './useExperimentalProductions'
import { isProductionRevision } from './detect'
import { hasEdits } from './edits'
import { sessionFor, sessionKey } from './session'
import { isVideo } from '../utils/mediaTypes'

export function useProductionHero(
  revision: () => { media_id: number; file_format?: string; sidecars?: Array<Record<string, any>> } | null | undefined,
  assetId: () => number | null,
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
  const productionRef = ref<{ togglePlayback: () => void; savedMedia: () => Promise<number | null>; dirty: () => boolean } | null>(null)
  /** The place in the header for the editor's buttons. */
  const productionActions = ref<HTMLElement | null>(null)
  /** Once the version with this media is the one on screen, or something else is after a few seconds. */
  function shown(mediaId: number): Promise<void> {
    if (revision()?.media_id === mediaId) return nextTick()
    return new Promise(resolve => {
      const finish = () => { clearTimeout(timer); stop(); resolve() }
      const timer = setTimeout(finish, 5000)
      const stop = watch(() => revision()?.media_id, id => { if (id === mediaId) finish() }, { flush: 'post' })
    })
  }

  /** The media that is all of what is on screen, saved first where it is not; null when it could not be. */
  async function savedMedia(): Promise<number | null> {
    const asset = assetId()
    for (;;) {
      const id = await productionRef.value?.savedMedia() ?? null
      // A saved version is shown by an editor of its own, which has what was changed while it was saved.
      if (id != null) await shown(id)
      if (id == null || assetId() !== asset || !productionRef.value?.dirty()) return id
    }
  }
  return { savedMedia, production, productionRef, productionActions, canEdit, isNamed, startEditing }
}
