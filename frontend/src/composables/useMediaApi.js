import axios from 'axios'
import { getCurrentProfileId, getCurrentDbGuid } from './useProfile'
import { getApiBase, getMediaApiBase } from '../apiConfig'
import { getCachedPin } from './usePinLock'
import { useDesktopDownload } from './useDesktopDownload'
import { useTheme } from './useTheme'
import { addToast } from './useToasts'
import { IMAGE_VARIANT_URL_VERSION, THUMB_LONG_SIDE, pickImageTier, tierServesOriginal } from '../utils/imageTiers'
import { isRemoteBackend } from './useImageDelivery'

// Use dynamic API base - will be '/api' in dev, 'http://127.0.0.1:PORT/api' in Tauri
function getAPIBase() {
  return getApiBase()
}

function getMediaBase() {
  return getMediaApiBase()
}

export function useMediaApi() {
  async function fetchMedia(params) {
    const response = await axios.get(`${getAPIBase()}/media`, { params })
    return response.data
  }

  async function fetchMediaIds(params) {
    const response = await axios.get(`${getAPIBase()}/media/ids`, { params })
    return response.data
  }

  async function getMediaItem(id, options = {}) {
    const params = {}
    if (options.includeTrashed) {
      params.include_trashed = true
    }
    const response = await axios.get(`${getAPIBase()}/media/${id}`, { params })
    return response.data
  }

  /**
   * Fetch multiple media items in one HTTP call. Returns a Map<number, item>
   * for items that exist. Falls back to individual GETs when talking to an
   * older remote backend or mock that does not serve POST /api/media/batch-get.
   */
  async function getMediaItemsBatch(ids, options = {}) {
    const uniqueIds = [...new Set((ids || []).map(Number).filter(id => Number.isFinite(id) && id > 0))]
    const result = new Map()
    if (!uniqueIds.length) return result

    const includeTrashed = Boolean(options.includeTrashed)
    // Bounded fallback when talking to an older remote backend that predates
    // POST /api/media/batch-get. Only 404 means missing; transient errors
    // propagate so callers retry rather than caching a page of placeholders.
    const fallbackOneByOne = async (batchIds) => {
      const CONCURRENCY = 6
      let cursor = 0
      const workers = Array.from({ length: Math.min(CONCURRENCY, batchIds.length) }, async () => {
        while (cursor < batchIds.length) {
          const id = batchIds[cursor++]
          try {
            const item = await getMediaItem(id, { includeTrashed })
            if (item) result.set(id, item)
          } catch (err) {
            if (err?.response?.status === 404) continue
            throw err
          }
        }
      })
      await Promise.all(workers)
    }

    const CHUNK = 100
    for (let i = 0; i < uniqueIds.length; i += CHUNK) {
      const chunk = uniqueIds.slice(i, i + CHUNK)
      let needsFallback = false
      try {
        const response = await axios.post(`${getAPIBase()}/media/batch-get`, {
          media_ids: chunk,
          include_trashed: includeTrashed,
        })
        const items = response?.data?.items
        if (items && typeof items === 'object' && !Array.isArray(items)) {
          for (const [rawId, item] of Object.entries(items)) {
            const numId = Number(rawId)
            if (item && Number.isFinite(numId)) result.set(numId, item)
          }
        } else {
          needsFallback = true
        }
      } catch (error) {
        const status = error?.response?.status
        if (status === 404 || status === 405 || status === 501) {
          needsFallback = true
        } else {
          throw error
        }
      }
      if (needsFallback) {
        await fallbackOneByOne(chunk)
      }
    }
    return result
  }

  async function findMediaIndex(mediaId, params) {
    const response = await axios.get(`${getAPIBase()}/media/${mediaId}/find-index`, { params })
    return response.data
  }

  async function searchSimilarMedia(mediaId, topK = 100) {
    const response = await axios.post(`${getAPIBase()}/search/similar`, {
      media_id: mediaId,
      top_k: topK
    })
    return response.data
  }

  async function getStats() {
    const response = await axios.get(`${getAPIBase()}/stats`)
    return response.data
  }

  async function getConfig() {
    const response = await axios.get(`${getAPIBase()}/config`)
    return response.data
  }

  async function getFilterCounts(params = {}) {
    const response = await axios.get(`${getAPIBase()}/filter-counts`, { params })
    return response.data
  }

  // Thumbnail URL version - bump this when thumbnail generation algorithm changes
  // to force browser cache invalidation (v14 = content-aware disk cache keys).
  const THUMBNAIL_URL_VERSION = 14
  // Cache-policy URL version: distinguishes Phase 2 no-store / surgical-cache URLs
  // from legacy 1-year `immutable` browser HTTP disk cache entries on upgrade.
  const MEDIA_CACHE_POLICY_VERSION = 2

  const { resolvedTheme } = useTheme()

  function withCacheVersion(url) {
    return `${url}${url.includes('?') ? '&' : '?'}cv=${MEDIA_CACHE_POLICY_VERSION}`
  }

  // <img> and <video> cannot send the PIN header, so a PIN-protected
  // profile's media URLs carry its PIN in the query. Others are unchanged.
  function withPin(url) {
    const pin = getCachedPin(getCurrentProfileId())
    if (!pin) return url
    return `${url}${url.includes('?') ? '&' : '?'}pin=${encodeURIComponent(pin)}`
  }

  function getThumbnailUrl(fileHashOrMediaId, size = null, options = {}) {
    const dbGuid = getCurrentDbGuid()
    const isMediaId = typeof fileHashOrMediaId === 'number'
    const mode = options.mode || 'crop'

    if (dbGuid) {
      // New db_guid URL format (globally unique, cache-safe)
      const urlParams = new URLSearchParams({
        v: THUMBNAIL_URL_VERSION,
        cv: MEDIA_CACHE_POLICY_VERSION,
      })
      if (size) urlParams.append('size', size)
      if (mode !== 'crop') urlParams.append('mode', mode)
      urlParams.append('theme', resolvedTheme.value)
      const params = `?${urlParams.toString()}`
      if (isMediaId) {
        return withPin(`${getMediaBase()}/db/${dbGuid}/media/${fileHashOrMediaId}/thumbnail${params}`)
      }
      return withPin(`${getMediaBase()}/db/${dbGuid}/thumbnail/${fileHashOrMediaId}${params}`)
    }
    // Fallback to old format if db_guid not yet loaded
    const profileId = getCurrentProfileId()
    const urlParams = new URLSearchParams({
      profile: profileId,
      v: THUMBNAIL_URL_VERSION,
      cv: MEDIA_CACHE_POLICY_VERSION,
    })
    if (size) urlParams.append('size', size)
    if (mode !== 'crop') urlParams.append('mode', mode)
    urlParams.append('theme', resolvedTheme.value)
    if (isMediaId) {
      return withPin(`${getMediaBase()}/media/${fileHashOrMediaId}/thumbnail?${urlParams.toString()}`)
    }
    return withPin(`${getMediaBase()}/thumbnail/${fileHashOrMediaId}?${urlParams.toString()}`)
  }

  function getMediaFileUrl(fileHashOrMediaId) {
    const dbGuid = getCurrentDbGuid()
    const isMediaId = typeof fileHashOrMediaId === 'number'

    if (dbGuid) {
      // New db_guid URL format (globally unique, cache-safe)
      if (isMediaId) {
        return withPin(withCacheVersion(`${getMediaBase()}/db/${dbGuid}/media/${fileHashOrMediaId}/file`))
      }
      return withPin(withCacheVersion(`${getMediaBase()}/db/${dbGuid}/media/by-hash/${fileHashOrMediaId}/file`))
    }
    // Fallback to old format if db_guid not yet loaded
    const profileId = getCurrentProfileId()
    if (isMediaId) {
      return withPin(withCacheVersion(`${getMediaBase()}/media/${fileHashOrMediaId}/file?profile=${profileId}`))
    }
    return withPin(withCacheVersion(`${getMediaBase()}/media/by-hash/${fileHashOrMediaId}/file?profile=${profileId}`))
  }

  // A named delivery variant ('screen' | 'full') of an image, by hash. The
  // backend answers with the original bytes when the variant would not help;
  // getImageTierUrl applies the same rule up front so the browser cache sees
  // one URL per distinct set of pixels.
  function getImageVariantUrl(fileHash, tier) {
    const dbGuid = getCurrentDbGuid()
    const version = `v=${IMAGE_VARIANT_URL_VERSION}&cv=${MEDIA_CACHE_POLICY_VERSION}`
    if (dbGuid) return withPin(`${getMediaBase()}/db/${dbGuid}/media/by-hash/${fileHash}/variant/${tier}?${version}`)
    return withPin(`${getMediaBase()}/media/by-hash/${fileHash}/variant/${tier}?profile=${getCurrentProfileId()}&${version}`)
  }

  /**
   * The URL for one delivery tier of `item` ('thumb' | 'screen' | 'full' |
   * 'original'). `item` needs file_hash, file_format, width, height, file_size.
   */
  function getImageTierUrl(item, tier) {
    const fileHash = item?.file_hash
    if (!fileHash) return ''
    if (tier === 'thumb') return getThumbnailUrl(fileHash, THUMB_LONG_SIDE, { mode: 'fit' })
    if (tier === 'original' || tierServesOriginal(item, tier)) return getMediaFileUrl(fileHash)
    return getImageVariantUrl(fileHash, tier)
  }

  /** URL of the smallest tier that covers `needed` device px. */
  function getImageUrlFor(item, needed, options = {}) {
    return getImageTierUrl(item, pickImageTier(item, needed, { remote: options.remote ?? isRemoteBackend() }))
  }

  // SVG documents render through an <img>, which cannot send the X-Profile-ID
  // header the profile middleware requires — so the URL carries its database in
  // the path, same as thumbnails and files.
  function getSvgDocumentUrl(mediaId) {
    const dbGuid = getCurrentDbGuid()
    if (dbGuid) {
      return withPin(withCacheVersion(`${getMediaBase()}/db/${dbGuid}/media/${mediaId}/svg`))
    }
    return withPin(withCacheVersion(`${getMediaBase()}/media/${mediaId}/svg?profile=${getCurrentProfileId()}`))
  }

  function getMseLoopUrls(fileHash) {
    const dbGuid = getCurrentDbGuid()
    if (dbGuid) {
      const base = `${getMediaBase()}/db/${dbGuid}/media/by-hash/${fileHash}/mse-loop`
      // The playback URL's query rides into its HLS playlists and parts.
      return {
        manifest: withPin(withCacheVersion(base)),
        playback: withPin(withCacheVersion(`${getMediaBase()}/db/${dbGuid}/media/by-hash/${fileHash}/playback`)),
        init: withPin(withCacheVersion(`${base}/init`)),
        segment: withPin(withCacheVersion(`${base}/segment`)),
      }
    }
    const profileId = getCurrentProfileId()
    const base = `${getMediaBase()}/media/by-hash/${fileHash}/mse-loop`
    const query = withPin(withCacheVersion(`?profile=${encodeURIComponent(profileId)}`))
    return {
      manifest: `${base}${query}`,
      playback: `${getMediaBase()}/media/by-hash/${fileHash}/playback${query}`,
      init: `${base}/init${query}`,
      segment: `${base}/segment${query}`,
    }
  }

  function getProgressStream() {
    return new EventSource(`${getAPIBase()}/progress`)
  }

  // ===== Markers =====
  async function getMarkers() {
    const response = await axios.get(`${getAPIBase()}/markers`)
    return response.data
  }

  async function addMarkerToMedia(mediaId, markerId) {
    const response = await axios.post(`${getAPIBase()}/media/${mediaId}/markers/${markerId}`)
    return response.data
  }

  async function removeMarkerFromMedia(mediaId, markerId) {
    const response = await axios.delete(`${getAPIBase()}/media/${mediaId}/markers/${markerId}`)
    return response.data
  }

  async function bulkMarkerOperation(mediaIds, markerId, add = true) {
    const response = await axios.post(`${getAPIBase()}/media/batch/markers`, {
      media_ids: mediaIds.map(id => parseInt(id)),
      marker_id: parseInt(markerId),
      add
    })
    return response.data
  }

  // ===== Tags =====
  async function getTags(withCounts = false) {
    const params = { with_counts: withCounts }
    const response = await axios.get(`${getAPIBase()}/tags`, { params })
    return response.data
  }

  async function createTag(tagText) {
    const response = await axios.post(`${getAPIBase()}/tags`, { tag_text: tagText })
    return response.data
  }

  async function addTagsToMedia(mediaId, tags) {
    const response = await axios.post(`${getAPIBase()}/media/${mediaId}/tags`, { tags })
    return response.data
  }

  async function removeTagFromMedia(mediaId, tagId) {
    const response = await axios.delete(`${getAPIBase()}/media/${mediaId}/tags/${tagId}`)
    return response.data
  }

  async function bulkTagOperation(mediaIds, tagTexts = [], removeTagIds = []) {
    const payload = {
      media_ids: mediaIds.map(id => parseInt(id)),
      tag_texts: tagTexts
    }

    // Only include remove_tag_ids if there are any
    if (removeTagIds.length > 0) {
      payload.remove_tag_ids = removeTagIds.map(id => parseInt(id))
    }

    console.log('bulkTagOperation payload:', payload)
    const response = await axios.post(`${getAPIBase()}/media/batch/tags`, payload)
    return response.data
  }

  async function deleteTag(tagId) {
    const response = await axios.delete(`${getAPIBase()}/tags/${tagId}`)
    return response.data
  }

  // ===== Collections =====
  async function getCollections(projectId = null, config = {}) {
    const params = {}
    if (projectId != null) params.project_id = projectId
    const response = await axios.get(`${getAPIBase()}/collections`, { ...config, params })
    return response.data
  }

  async function createCollection(name = '', projectId = null) {
    const response = await axios.post(`${getAPIBase()}/collections`, { name, project_id: projectId })
    return response.data
  }

  async function getCollection(collectionId, config = {}) {
    const response = await axios.get(`${getAPIBase()}/collections/${collectionId}`, config)
    return response.data
  }

  async function updateCollection(collectionId, updates) {
    const response = await axios.put(`${getAPIBase()}/collections/${collectionId}`, updates)
    return response.data
  }

  async function deleteCollection(collectionId) {
    const response = await axios.delete(`${getAPIBase()}/collections/${collectionId}`)
    return response.data
  }

  async function restoreCollection(collectionId) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/restore`)
    return response.data
  }

  async function createCollectionSection(collectionId, name = null) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/sections`, { name })
    return response.data
  }

  async function updateCollectionSection(sectionId, updates) {
    const response = await axios.put(`${getAPIBase()}/collections/sections/${sectionId}`, updates)
    return response.data
  }

  async function deleteCollectionSection(sectionId) {
    const response = await axios.delete(`${getAPIBase()}/collections/sections/${sectionId}`)
    return response.data
  }

  async function reorderCollectionSections(collectionId, sectionIds) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/sections/reorder`, {
      section_ids: sectionIds
    })
    return response.data
  }

  async function addMediaToCollection(collectionId, mediaIds, sectionId = null) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/items`, {
      media_ids: mediaIds.map(id => parseInt(id)),
      section_id: sectionId == null ? null : parseInt(sectionId)
    })
    return response.data
  }

  async function removeMediaFromCollectionSection(sectionId, mediaId) {
    const response = await axios.delete(`${getAPIBase()}/collections/sections/${sectionId}/items/${mediaId}`)
    return response.data
  }

  async function moveCollectionItem(collectionId, mediaId, fromSectionId, toSectionId, targetIndex) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/items/move`, {
      media_id: parseInt(mediaId),
      from_section_id: parseInt(fromSectionId),
      to_section_id: parseInt(toSectionId),
      target_index: targetIndex
    })
    return response.data
  }

  async function bulkRemoveFromCollection(collectionId, mediaIds) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/items/bulk-remove`, {
      media_ids: mediaIds.map(id => parseInt(id))
    })
    return response.data
  }

  async function bulkMoveCollectionItems(collectionId, mediaIds, toSectionId) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/items/bulk-move`, {
      media_ids: mediaIds.map(id => parseInt(id)),
      to_section_id: parseInt(toSectionId)
    })
    return response.data
  }

  async function getMediaCollections(mediaId) {
    const response = await axios.get(`${getAPIBase()}/media/${mediaId}/collections`)
    return response.data
  }

  async function duplicateCollection(collectionId) {
    const response = await axios.post(`${getAPIBase()}/collections/${collectionId}/duplicate`)
    return response.data
  }

  // ===== Projects =====
  async function getProjects() {
    const response = await axios.get(`${getAPIBase()}/projects`)
    return response.data
  }

  async function createProject(name = '') {
    const response = await axios.post(`${getAPIBase()}/projects`, { name })
    return response.data
  }

  async function getProject(projectId) {
    const response = await axios.get(`${getAPIBase()}/projects/${projectId}`)
    return response.data
  }

  async function updateProject(projectId, updates) {
    const response = await axios.put(`${getAPIBase()}/projects/${projectId}`, updates)
    return response.data
  }

  async function deleteProject(projectId) {
    const response = await axios.delete(`${getAPIBase()}/projects/${projectId}`)
    return response.data
  }

  async function addMediaToProject(projectId, mediaIds) {
    const response = await axios.post(`${getAPIBase()}/projects/${projectId}/assets`, {
      media_ids: mediaIds.map(id => parseInt(id))
    })
    return response.data
  }

  async function removeMediaFromProject(projectId, mediaId) {
    const response = await axios.delete(`${getAPIBase()}/projects/${projectId}/assets/${mediaId}`)
    return response.data
  }

  async function getMediaProjects(mediaId) {
    const response = await axios.get(`${getAPIBase()}/media/${mediaId}/projects`)
    return response.data
  }

  // ===== Delete & Trash =====
  async function deleteMedia(mediaId) {
    const response = await axios.delete(`${getAPIBase()}/media/${mediaId}`)
    return response.data
  }

  async function bulkDeleteMedia(mediaIds) {
    const response = await axios.post(`${getAPIBase()}/media/batch/delete`, {
      media_ids: mediaIds.map(id => parseInt(id))
    })
    return response.data
  }

  async function getTrash(params = {}) {
    const response = await axios.get(`${getAPIBase()}/trash`, { params })
    return response.data
  }

  async function getTrashFilterCounts(params = {}) {
    const response = await axios.get(`${getAPIBase()}/trash/filter-counts`, { params })
    return response.data
  }

  async function restoreFromTrash(mediaId) {
    const response = await axios.post(`${getAPIBase()}/trash/${mediaId}/restore`)
    return response.data
  }

  async function permanentlyDeleteMedia(mediaId) {
    const response = await axios.delete(`${getAPIBase()}/trash/${mediaId}`)
    return response.data
  }

  async function emptyTrash() {
    const mediaIds = []
    let page = 1
    while (true) {
      const trash = await axios.get(`${getAPIBase()}/trash`, {
        params: { page, page_size: 200 },
      })
      mediaIds.push(...(trash.data.items || []).map(item => Number(item.id)))
      if (mediaIds.length >= (trash.data.total || 0)) break
      page += 1
    }
    if (!mediaIds.length) {
      return { status: 'accepted', operation: null, accepted: 0 }
    }
    const response = await axios.post(`${getAPIBase()}/trash/batch/delete`, {
      media_ids: mediaIds,
    })
    return response.data
  }

  async function getActiveDeleteOperation() {
    const response = await axios.get(`${getAPIBase()}/delete-operations/active`)
    return response.data
  }

  async function getDeleteOperation(operationId) {
    const response = await axios.get(`${getAPIBase()}/delete-operations/${operationId}`)
    return response.data
  }

  async function retryDeleteOperation(operationId) {
    const response = await axios.post(`${getAPIBase()}/delete-operations/${operationId}/retry`)
    return response.data
  }

  async function retryFailedDeleteOperations() {
    const response = await axios.post(`${getAPIBase()}/delete-operations/retry-failed`)
    return response.data
  }

  async function bulkRestoreFromTrash(mediaIds) {
    const response = await axios.post(`${getAPIBase()}/trash/batch/restore`, {
      media_ids: mediaIds.map(id => parseInt(id))
    })
    return response.data
  }

  async function bulkPermanentlyDelete(mediaIds) {
    const response = await axios.post(`${getAPIBase()}/trash/batch/delete`, {
      media_ids: mediaIds.map(id => parseInt(id))
    })
    return response.data
  }

  // ===== Face Detection =====
  async function getMediaFaces(mediaId) {
    const response = await axios.get(`${getAPIBase()}/media/${mediaId}/faces`)
    return response.data
  }

  // Batch face focal points for object-cover framing. Returns
  // { [mediaId]: { x, y } | null } — CSS object-position percentages of the
  // face centroid (null when no faces were detected).
  async function getFaceObjectPositions(mediaIds) {
    const ids = [...new Set((mediaIds || []).map(id => parseInt(id)).filter(Number.isFinite))]
    if (!ids.length) return {}
    const response = await axios.post(`${getAPIBase()}/media/face-positions`, { media_ids: ids })
    return response.data
  }

  // ===== Saved Views =====
  async function getSavedViews() {
    const response = await axios.get(`${getAPIBase()}/saved-views`)
    return response.data
  }

  async function getSavedView(viewId) {
    const response = await axios.get(`${getAPIBase()}/saved-views/${viewId}`)
    return response.data
  }

  async function createSavedView(name, filters, sortBy = 'created_desc', projectId = null) {
    const response = await axios.post(`${getAPIBase()}/saved-views`, {
      name,
      filters,
      sort_by: sortBy,
      project_id: projectId
    })
    return response.data
  }

  async function updateSavedView(viewId, updates) {
    // Convert camelCase to snake_case if needed
    const payload = {}
    if (updates.name !== undefined) payload.name = updates.name
    if (updates.filters !== undefined) payload.filters = updates.filters
    if (updates.sortBy !== undefined) payload.sort_by = updates.sortBy
    if (updates.pinned !== undefined) payload.pinned = updates.pinned

    const response = await axios.put(`${getAPIBase()}/saved-views/${viewId}`, payload)
    return response.data
  }

  async function deleteSavedView(viewId) {
    const response = await axios.delete(`${getAPIBase()}/saved-views/${viewId}`)
    return response.data
  }

  async function reorderSavedView(viewId, direction) {
    const response = await axios.post(`${getAPIBase()}/saved-views/${viewId}/reorder`, { direction })
    return response.data
  }

  // ===== Download =====
  /**
   * Download one or more media files.
   * This is the SINGLE entry point for all downloads in the app.
   * - Single file: downloads directly with original filename
   * - Multiple files: downloads as a zip file
   * Works in both browser and Tauri.
   */
  async function downloadMedia(mediaIds) {
    if (!mediaIds || mediaIds.length === 0) {
      console.warn('[useMediaApi] downloadMedia called with no media IDs')
      return
    }

    const { downloadFromResponse } = useDesktopDownload()

    try {
      // Use axios to get the file as a blob
      // The backend returns the file with proper Content-Disposition header
      const response = await axios.post(
        `${getAPIBase()}/media/download`,
        { media_ids: mediaIds.map(id => parseInt(id)) },
        { responseType: 'blob' }
      )

      // Extract filename from Content-Disposition header
      // Axios headers can be accessed via get() method or bracket notation
      const contentDisposition = response.headers['content-disposition'] || response.headers.get?.('content-disposition')
      let filename = 'download'
      if (contentDisposition) {
        const match = contentDisposition.match(/filename="([^"]+)"/)
        if (match) {
          filename = match[1]
        }
      }

      // Use the Tauri-aware download helper (works in both Tauri and browser)
      await downloadFromResponse(response.data, filename)
    } catch (error) {
      console.error('[useMediaApi] Download failed:', error)
      addToast(error instanceof Error ? error.message : 'Download failed. Please try again.', 'error')
      throw error
    }
  }

  /**
   * Create a set (.stimmaset.json) from selected media items.
   * @param {number[]} mediaIds - Array of media IDs to include in the set
   * @param {string} [title] - Optional title for the set
   * @param {number} [projectId] - Project context the set is created in; the set is attached to it
   * @returns {Promise<{file_path: string, title: string, item_count: number}>}
   */
  async function createSetFromMedia(mediaIds, title = null, projectId = null, assetIds = null) {
    const payload = assetIds?.length ? { asset_ids: assetIds } : { media_ids: mediaIds }
    if (title) {
      payload.title = title
    }
    if (projectId) {
      payload.project_id = projectId
    }
    const response = await axios.post(`${getAPIBase()}/media/sets`, payload)
    return response.data
  }

  return {
    fetchMedia,
    fetchMediaIds,
    getMediaItem,
    getMediaItemsBatch,
    findMediaIndex,
    searchSimilarMedia,
    getStats,
    getConfig,
    getFilterCounts,
    getThumbnailUrl,
    getMediaFileUrl,
    getImageVariantUrl,
    getImageTierUrl,
    getImageUrlFor,
    getSvgDocumentUrl,
    getMseLoopUrls,
    getProgressStream,
    // Markers
    getMarkers,
    addMarkerToMedia,
    removeMarkerFromMedia,
    bulkMarkerOperation,
    // Tags
    getTags,
    createTag,
    addTagsToMedia,
    removeTagFromMedia,
    bulkTagOperation,
    deleteTag,
    // Collections
    getCollections,
    getMediaCollections,
    duplicateCollection,
    createCollection,
    getCollection,
    updateCollection,
    deleteCollection,
    restoreCollection,
    createCollectionSection,
    updateCollectionSection,
    deleteCollectionSection,
    reorderCollectionSections,
    addMediaToCollection,
    removeMediaFromCollectionSection,
    moveCollectionItem,
    bulkRemoveFromCollection,
    bulkMoveCollectionItems,
    // Projects
    getProjects,
    createProject,
    getProject,
    updateProject,
    deleteProject,
    addMediaToProject,
    removeMediaFromProject,
    getMediaProjects,
    // Delete & Trash
    deleteMedia,
    bulkDeleteMedia,
    getTrash,
    getTrashFilterCounts,
    restoreFromTrash,
    permanentlyDeleteMedia,
    emptyTrash,
    getActiveDeleteOperation,
    getDeleteOperation,
    retryDeleteOperation,
    retryFailedDeleteOperations,
    bulkRestoreFromTrash,
    bulkPermanentlyDelete,
    // Face Detection
    getMediaFaces,
    getFaceObjectPositions,
    // Saved Views
    getSavedViews,
    getSavedView,
    createSavedView,
    updateSavedView,
    deleteSavedView,
    reorderSavedView,
    // Download
    downloadMedia,
    // Sets
    createSetFromMedia
  }
}
