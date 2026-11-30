/**
 * Evict deleted/trashed media and asset references from active tool state
 * (remixSource, inputImages, inpaintRefImages, inputVideos, inputAudios,
 * videoImages) so deleted items never remain in memory or synced workspace state.
 */

export interface MediaEvictionIds {
  mediaIds?: Array<number | string>
  assetIds?: Array<number | string>
}

export interface ToolEvictionTarget {
  globalPrefs: {
    inputImages?: any[]
    inpaintRefImages?: any[]
    inputVideos?: any[]
    inputAudios?: any[]
  }
  videoImages?: {
    startImage: any | null
    endImage: any | null
  }
  remixSource?: { value: any | null }
  dismissedRemix?: { value: any | null }
}

export interface ToolEvictionResult {
  changed: boolean
  globalPrefsChanged: boolean
  removedInputImageIndices: number[]
  inpaintSourceRemoved: boolean
  previousInputImageCount: number
  survivingInputImageCount: number
}

function toPositiveIdSet(values?: Array<number | string>): Set<number> {
  const out = new Set<number>()
  for (const raw of values || []) {
    const id = Number(raw)
    if (!Number.isNaN(id) && id > 0) out.add(id)
  }
  return out
}

export function extractDeletionIds(data: any): { mediaIds: number[]; assetIds: number[] } {
  if (!data || typeof data !== 'object') return { mediaIds: [], assetIds: [] }
  const mediaRaw = Array.isArray(data.media_ids)
    ? data.media_ids
    : (data.media_id != null ? [data.media_id] : [])
  const assetRaw = Array.isArray(data.asset_ids)
    ? data.asset_ids
    : (data.asset_id != null
        ? [data.asset_id]
        : (data.asset?.id != null ? [data.asset.id] : []))
  return {
    mediaIds: [...toPositiveIdSet(mediaRaw)],
    assetIds: [...toPositiveIdSet(assetRaw)],
  }
}

export function itemMatchesDeletedIds(
  item: any,
  mediaIdSet: Set<number>,
  assetIdSet: Set<number>,
): boolean {
  if (!item || typeof item !== 'object') return false
  const candidateMediaIds = [item.mediaId, item.media_id, item.id]
  for (const raw of candidateMediaIds) {
    if (raw == null) continue
    const id = Number(raw)
    if (!Number.isNaN(id) && id > 0 && mediaIdSet.has(id)) return true
  }
  const candidateAssetIds = [item.assetId, item.asset_id]
  for (const raw of candidateAssetIds) {
    if (raw == null) continue
    const id = Number(raw)
    if (!Number.isNaN(id) && id > 0 && assetIdSet.has(id)) return true
  }
  return false
}

export function evictDeletedMediaFromToolState(
  target: ToolEvictionTarget,
  ids: MediaEvictionIds,
): ToolEvictionResult {
  const mediaIdSet = toPositiveIdSet(ids.mediaIds)
  const assetIdSet = toPositiveIdSet(ids.assetIds)
  const prevImages = Array.isArray(target.globalPrefs?.inputImages) ? target.globalPrefs.inputImages : []

  if (!mediaIdSet.size && !assetIdSet.size) {
    return {
      changed: false,
      globalPrefsChanged: false,
      removedInputImageIndices: [],
      inpaintSourceRemoved: false,
      previousInputImageCount: prevImages.length,
      survivingInputImageCount: prevImages.length,
    }
  }

  let changed = false
  let globalPrefsChanged = false
  const removedInputImageIndices: number[] = []

  // 1. inputImages (track removed slot indices for paint/mask blob cleanup)
  if (prevImages.length > 0) {
    const surviving: any[] = []
    for (let i = 0; i < prevImages.length; i++) {
      if (itemMatchesDeletedIds(prevImages[i], mediaIdSet, assetIdSet)) {
        removedInputImageIndices.push(i)
      } else {
        surviving.push(prevImages[i])
      }
    }
    if (removedInputImageIndices.length > 0) {
      target.globalPrefs.inputImages = surviving
      changed = true
      globalPrefsChanged = true
    }
  }

  // 2. inpaintRefImages, inputVideos, inputAudios
  for (const listKey of ['inpaintRefImages', 'inputVideos', 'inputAudios'] as const) {
    const list = target.globalPrefs?.[listKey]
    if (!Array.isArray(list) || list.length === 0) continue
    const surviving = list.filter(item => !itemMatchesDeletedIds(item, mediaIdSet, assetIdSet))
    if (surviving.length !== list.length) {
      target.globalPrefs[listKey] = surviving
      changed = true
      globalPrefsChanged = true
    }
  }

  // 3. videoImages (startImage / endImage)
  if (target.videoImages) {
    if (target.videoImages.startImage && itemMatchesDeletedIds(target.videoImages.startImage, mediaIdSet, assetIdSet)) {
      target.videoImages.startImage = null
      changed = true
    }
    if (target.videoImages.endImage && itemMatchesDeletedIds(target.videoImages.endImage, mediaIdSet, assetIdSet)) {
      target.videoImages.endImage = null
      changed = true
    }
  }

  // 4. remixSource & dismissedRemix
  if (target.remixSource?.value && itemMatchesDeletedIds(target.remixSource.value, mediaIdSet, assetIdSet)) {
    target.remixSource.value = null
    changed = true
  }
  if (target.dismissedRemix?.value && itemMatchesDeletedIds(target.dismissedRemix.value, mediaIdSet, assetIdSet)) {
    target.dismissedRemix.value = null
    changed = true
  }

  const survivingCount = Array.isArray(target.globalPrefs?.inputImages)
    ? target.globalPrefs.inputImages.length
    : 0

  return {
    changed,
    globalPrefsChanged,
    removedInputImageIndices,
    inpaintSourceRemoved: removedInputImageIndices.includes(0),
    previousInputImageCount: prevImages.length,
    survivingInputImageCount: survivingCount,
  }
}
