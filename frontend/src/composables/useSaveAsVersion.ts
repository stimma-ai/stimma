import axios from 'axios'
import { computed, inject, nextTick, reactive, ref, watch, type InjectionKey, type Ref } from 'vue'
import { getApiBase } from '../apiConfig'

/**
 * Where trashing a result really goes. The Tool View provides it so every way
 * of trashing a result (its trash button, the right-click menu, the slideshow)
 * removes just the version when the result became one, never the whole item.
 * Resolves to the Asset to trash, or null to stop.
 */
export const RESULT_TRASH_TARGET: InjectionKey<(mediaId: number | null | undefined, assetId: number) => Promise<number | null>> = Symbol('resultTrashTarget')

/** Fired on window when a version becomes an item of its own: { mediaId, assetId }. */
export const VERSION_SPLIT_EVENT = 'stimma:version-split'

export function useResultTrashTarget() {
  return inject(RESULT_TRASH_TARGET, null)
}

/**
 * "New version": a Tool View run whose result becomes its input's next version
 * (an Asset revision) instead of a new Asset. This resolves the input's Asset
 * and the number the next version would get, knows which results became
 * versions (and which number), and splits a version back out as its own Asset.
 */

export interface VersionTarget {
  /** The input Media this target was resolved for. */
  mediaId: number
  assetId: number
  nextVersion: number
}

interface RevisionsResponse {
  items?: Array<{ revision_number: number; primary_media_id: number }>
  asset_type?: string
  state?: string
  next_revision_number?: number
}

// Containers keep their members on revision rows; versioning them from a tool
// run isn't supported (the server refuses too).
const CONTAINER_TYPES = new Set(['set', 'grid', 'sprite', 'package', 'sheet', 'element'])

/** True when the job's result was saved as a version of the Asset it named. */
export function isVersionJob(job: any): boolean {
  return job?.output_disposition === 'revision'
    && job.result_asset_id != null
    && String(job.result_asset_id) === String(job.output_context_id)
}

export function useSaveAsVersion(
  inputMediaId: Ref<number | null>,
  /** What the tool makes: a version must be the same kind of thing as its item.
   *  Null for tools that make whatever they're given (filters). */
  outputType: Ref<'image' | 'video' | 'audio' | null>,
) {
  const target = ref<VersionTarget | null>(null)
  // Per Asset: result Media id -> its version number.
  const numbers = reactive(new Map<number, Map<number, number>>())
  const loading = new Map<number, Promise<RevisionsResponse | null>>()

  async function loadRevisions(assetId: number): Promise<RevisionsResponse | null> {
    let pending = loading.get(assetId)
    if (!pending) {
      pending = axios.get<RevisionsResponse>(`${getApiBase()}/assets/${assetId}/revisions`)
        .then(r => r.data)
        .catch(() => null)
        .finally(() => loading.delete(assetId))
      loading.set(assetId, pending)
    }
    const data = await pending
    if (data) {
      numbers.set(assetId, new Map((data.items || []).map(r => [r.primary_media_id, r.revision_number])))
    }
    return data
  }

  let resolveSeq = 0
  let resolving: Promise<void> = Promise.resolve()
  function resolveTarget(): Promise<void> {
    resolving = findTarget()
    return resolving
  }

  /** Resolves once the target matches the input, after the input changed. */
  async function targetSettled(): Promise<void> {
    await nextTick()
    let seen: Promise<void>
    do { seen = resolving; await seen } while (seen !== resolving)
  }

  async function findTarget(): Promise<void> {
    const seq = ++resolveSeq
    const mediaId = inputMediaId.value
    // A target belongs to one input; never let the last input's linger.
    if (target.value?.mediaId !== mediaId) target.value = null
    if (mediaId == null) return
    try {
      const media = (await axios.get(`${getApiBase()}/media/${mediaId}`)).data
      const assetId = Number(media?.asset_id)
      if (seq !== resolveSeq) return
      if (!assetId) { target.value = null; return }
      const data = await loadRevisions(assetId)
      if (seq !== resolveSeq) return
      const usable = data && data.state === 'active'
        && !CONTAINER_TYPES.has(data.asset_type || '')
        && (outputType.value == null || data.asset_type === outputType.value)
        && data.next_revision_number != null
      target.value = usable
        ? { mediaId, assetId, nextVersion: data!.next_revision_number! }
        : null
    } catch {
      if (seq === resolveSeq) target.value = null
    }
  }
  watch([inputMediaId, outputType], () => { void resolveTarget() }, { immediate: true })

  /** A version changed on some Asset: refresh what depends on it. */
  function assetChanged(assetId: number): void {
    if (target.value?.assetId === assetId) void resolveTarget()
    else if (numbers.has(assetId)) void loadRevisions(assetId)
  }

  /** The version number a result became, when it became one. */
  function versionOf(job: any): number | null {
    if (!isVersionJob(job)) return null
    const assetId = Number(job.result_asset_id)
    const known = numbers.get(assetId)
    if (!known) {
      void loadRevisions(assetId)
      return null
    }
    return known.get(job.result_media_id) ?? null
  }

  /**
   * The Asset to act on for a result's Media. The server says which Asset owns
   * it now (a version split off earlier has its own). When that Media is a
   * later version of its Asset, it's saved as its own Asset first and the new
   * id comes back; otherwise the owning Asset's id does.
   */
  async function splitIfVersion(mediaId: number): Promise<number> {
    const media = (await axios.get(`${getApiBase()}/media/${mediaId}`)).data
    const assetId = Number(media?.asset_id)
    if (!assetId) throw new Error('That result is no longer in the library')
    const revisions = await loadRevisions(assetId)
    if (!revisions) throw new Error('Couldn’t read the item’s versions')
    const revision = revisions.items?.find(r => r.primary_media_id === mediaId) as any
    if (!revision?.id) throw new Error('That version is no longer part of the item')
    if (revision.revision_number <= 1) return assetId
    const { data } = await axios.post(`${getApiBase()}/assets/${assetId}/revisions/${revision.id}/split`)
    const newAssetId = Number(data?.asset?.id ?? data?.asset?.asset_id)
    // Views showing this Media under its old item (the slideshow's cache) now
    // know it as the new one, so the new item's events reach them.
    window.dispatchEvent(new CustomEvent(VERSION_SPLIT_EVENT, { detail: { mediaId, assetId: newAssetId } }))
    void loadRevisions(assetId)
    if (target.value?.assetId === assetId) void resolveTarget()
    return newAssetId
  }

  return {
    // Only ever the target for the input in the slot right now.
    target: computed(() => (target.value?.mediaId === inputMediaId.value ? target.value : null)),
    versionOf,
    splitIfVersion,
    assetChanged,
    targetSettled,
  }
}
