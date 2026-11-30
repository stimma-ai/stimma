/**
 * Evict deleted/trashed media and asset entries from all in-memory SlideshowMode
 * caches so metadata, decoded image bitmaps, warmed video buffers, asset head
 * overrides, direct item updates, and source view stacks never retain deleted
 * items in memory.
 */

export interface SlideshowEvictionTarget {
  itemsCache: { value: Map<number, any> }
  metadataCache: { value: Map<string, any> }
  decodedImageCache: Map<string, { cancel?: () => void }>
  evictDecodedImage: (url: string) => void
  warmedVideoCache: Map<string, unknown>
  assetHeadOverrides: { value: Map<number, any> }
  reconciledAssetHeads: Map<number, unknown>
  directItemUpdates: { value: Map<number, any> }
  sourceViewStack: { value: Array<{ item: any; returnToIndex?: number }> }
  displayItem?: { value: any }
  itemIdentity: (item: any) => number | null | undefined
  itemPayloadId: (item: any) => number | null | undefined
}

function matchesUrlForEviction(
  url: string,
  hashes: Set<string>,
  mediaIds: Set<number>,
): boolean {
  for (const hash of hashes) {
    if (hash && url.includes(hash)) return true
  }
  for (const mediaId of mediaIds) {
    const pattern = new RegExp(`(?:^|/)(?:media|thumbnails|thumbnail|file)/${mediaId}(?:[/?#]|$)`)
    if (pattern.test(url)) return true
  }
  return false
}

export function evictSlideshowCaches(
  target: SlideshowEvictionTarget,
  removedIdentities: Set<number>,
  removedPayloadIds: Set<number> = new Set(),
): void {
  const identityIds = new Set<number>()
  for (const raw of removedIdentities || []) {
    const id = Number(raw)
    if (!Number.isNaN(id) && id > 0) identityIds.add(id)
  }
  const payloadIds = new Set<number>()
  for (const raw of removedPayloadIds || []) {
    const id = Number(raw)
    if (!Number.isNaN(id) && id > 0) payloadIds.add(id)
  }

  if (!identityIds.size && !payloadIds.size) return

  const evictedHashes = new Set<string>()

  const isRemovedItem = (item: any): boolean => {
    if (!item) return false
    const identity = target.itemIdentity(item)
    if (identity != null && identityIds.has(Number(identity))) return true
    const payloadId = target.itemPayloadId(item)
    if (payloadId != null && payloadIds.has(Number(payloadId))) return true
    return false
  }

  const recordEvictedItem = (item: any): void => {
    if (!item) return
    const identity = target.itemIdentity(item)
    if (identity != null && !Number.isNaN(Number(identity))) {
      identityIds.add(Number(identity))
    }
    const payloadId = target.itemPayloadId(item)
    if (payloadId != null && !Number.isNaN(Number(payloadId))) {
      payloadIds.add(Number(payloadId))
    }
    if (typeof item.file_hash === 'string' && item.file_hash) {
      evictedHashes.add(item.file_hash)
    }
  }

  // Gather hashes and cross-referenced IDs before clearing caches
  if (target.displayItem?.value && isRemovedItem(target.displayItem.value)) {
    recordEvictedItem(target.displayItem.value)
  }
  for (const item of target.itemsCache.value.values()) {
    if (isRemovedItem(item)) recordEvictedItem(item)
  }
  for (const [assetId, head] of target.assetHeadOverrides.value.entries()) {
    if (identityIds.has(Number(assetId)) || isRemovedItem(head)) {
      identityIds.add(Number(assetId))
      recordEvictedItem(head)
    }
  }
  for (const entry of target.sourceViewStack.value) {
    if (isRemovedItem(entry?.item)) recordEvictedItem(entry.item)
  }

  // 1. itemsCache
  let itemsChanged = false
  const nextItemsCache = new Map(target.itemsCache.value)
  for (const [index, item] of target.itemsCache.value.entries()) {
    if (isRemovedItem(item)) {
      nextItemsCache.delete(index)
      itemsChanged = true
    }
  }
  if (itemsChanged) {
    target.itemsCache.value = nextItemsCache
  }

  // 2. metadataCache ("identity:mediaId" -> metadata)
  let metadataChanged = false
  const nextMetadataCache = new Map(target.metadataCache.value)
  for (const key of target.metadataCache.value.keys()) {
    const [rawIdentity, rawPayload] = String(key).split(':')
    const keyIdentity = Number(rawIdentity)
    const keyPayload = Number(rawPayload)
    if (
      (!Number.isNaN(keyIdentity) && identityIds.has(keyIdentity))
      || (!Number.isNaN(keyPayload) && (payloadIds.has(keyPayload) || identityIds.has(keyPayload)))
    ) {
      nextMetadataCache.delete(key)
      metadataChanged = true
    }
  }
  if (metadataChanged) {
    target.metadataCache.value = nextMetadataCache
  }

  // 3. decodedImageCache
  if (evictedHashes.size || payloadIds.size) {
    for (const url of [...target.decodedImageCache.keys()]) {
      if (matchesUrlForEviction(url, evictedHashes, payloadIds)) {
        target.evictDecodedImage(url)
      }
    }
  }

  // 4. warmedVideoCache
  for (const hash of evictedHashes) {
    target.warmedVideoCache.delete(hash)
  }

  // 5. assetHeadOverrides
  let overridesChanged = false
  const nextOverrides = new Map(target.assetHeadOverrides.value)
  for (const [assetId, head] of target.assetHeadOverrides.value.entries()) {
    if (identityIds.has(Number(assetId)) || isRemovedItem(head)) {
      nextOverrides.delete(assetId)
      overridesChanged = true
    }
  }
  if (overridesChanged) {
    target.assetHeadOverrides.value = nextOverrides
  }

  // 6. reconciledAssetHeads
  for (const id of identityIds) {
    target.reconciledAssetHeads.delete(id)
  }

  // 7. directItemUpdates
  let directChanged = false
  const nextDirect = new Map(target.directItemUpdates.value)
  for (const id of payloadIds) {
    if (nextDirect.delete(id)) directChanged = true
  }
  for (const id of identityIds) {
    if (nextDirect.delete(id)) directChanged = true
  }
  if (directChanged) {
    target.directItemUpdates.value = nextDirect
  }

  // 8. sourceViewStack
  if (target.sourceViewStack.value.length > 0) {
    const remainingStack = target.sourceViewStack.value.filter(entry => !isRemovedItem(entry?.item))
    if (remainingStack.length !== target.sourceViewStack.value.length) {
      target.sourceViewStack.value = remainingStack
    }
  }
}
