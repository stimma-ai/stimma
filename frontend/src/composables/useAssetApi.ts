import axios, { type AxiosRequestConfig } from 'axios'
import { getApiBase } from '../apiConfig'

export interface AssetBrowserItem {
  asset_id: number
  media_id: number
  revision_id: number
  revision_number: number
  asset_state: 'active' | 'trashed' | 'deleting'
  asset_title?: string | null
  expires_at?: string | null
  file_hash: string
  file_format: string
  has_face_embeddings?: boolean
  [key: string]: unknown
}

export interface AssetBrowseResponse {
  items: AssetBrowserItem[]
  total: number
  page: number
  page_size: number
}

const api = () => getApiBase()

/**
 * Asset identity/organization API. Payload delivery and technical operations
 * deliberately remain in useMediaApi and require an explicit media_id.
 */
export function useAssetApi() {
  async function fetchAssets(params: Record<string, unknown> = {}, config: { signal?: AbortSignal } = {}): Promise<AssetBrowseResponse> {
    return (await axios.get(`${api()}/assets/browse`, { ...config, params })).data
  }

  async function fetchAssetIds(params: Record<string, unknown> = {}): Promise<{ ids: number[] }> {
    return (await axios.get(`${api()}/assets/browse/ids`, { params })).data
  }

  async function getAsset(assetId: number) {
    return (await axios.get(`${api()}/assets/${assetId}`)).data
  }

  async function getAssetBrowserItem(assetId: number, includeTrashed = false): Promise<AssetBrowserItem> {
    return (await axios.get(`${api()}/assets/item/${assetId}/browser`, {
      params: { include_trashed: includeTrashed || undefined },
    })).data
  }

  async function getRevisions(assetId: number) {
    return (await axios.get(`${api()}/assets/${assetId}/revisions`)).data
  }

  async function restoreRevision(assetId: number, revisionId: number) {
    return (await axios.post(`${api()}/assets/${assetId}/revisions/${revisionId}/restore`)).data
  }

  async function getDeletionPreview(assetId: number) {
    return (await axios.get(`${api()}/assets/${assetId}/deletion-preview`)).data
  }

  async function getContextualMedia(params: Record<string, unknown> = {}, config: { signal?: AbortSignal } = {}) {
    return (await axios.get(`${api()}/assets/contextual-media`, { ...config, params })).data
  }

  /** Keeps a contextual Media as an Asset, attached to `projectId` when given. */
  async function promoteContextualMedia(mediaId: number, projectId: number | null = null) {
    const scoped = projectId != null ? { project_id: projectId } : undefined
    return (await axios.post(
      `${api()}/assets/contextual-media/${mediaId}/promote`,
      scoped ?? {},
      { params: scoped },
    )).data
  }

  async function getTags(withCounts = false) {
    return (await axios.get(`${api()}/assets/tags`, {
      params: { with_counts: withCounts },
    })).data
  }

  async function getFilterCounts(params: Record<string, unknown> = {}) {
    return (await axios.get(`${api()}/assets/filter-counts`, { params })).data
  }

  async function getAvailableImplicitMarkers(params: Record<string, unknown> = {}) {
    return (await axios.get(`${api()}/assets/implicit-markers`, { params })).data
  }

  async function findAssetIndex(assetId: number, params: Record<string, unknown> = {}) {
    const { ids } = await fetchAssetIds(params)
    const index = ids.indexOf(assetId)
    if (index < 0) throw new Error(`Asset ${assetId} is not in this view`)
    return { asset_id: assetId, index, total: ids.length }
  }

  async function addMarker(assetId: number, markerId: number) {
    return (await axios.post(`${api()}/assets/item/${assetId}/markers/${markerId}`)).data
  }

  async function removeMarker(assetId: number, markerId: number) {
    return (await axios.delete(`${api()}/assets/item/${assetId}/markers/${markerId}`)).data
  }

  async function bulkMarker(assetIds: number[], markerId: number, add = true) {
    return (await axios.post(`${api()}/assets/batch/markers`, {
      asset_ids: assetIds,
      marker_id: markerId,
      add,
    })).data
  }

  async function addTags(assetId: number, tags: string[]) {
    return (await axios.post(`${api()}/assets/item/${assetId}/tags`, { tags })).data
  }

  async function removeTag(assetId: number, tagId: number) {
    return (await axios.delete(`${api()}/assets/item/${assetId}/tags/${tagId}`)).data
  }

  async function bulkTags(assetIds: number[], tagTexts: string[] = [], removeTagIds: number[] = []) {
    return (await axios.post(`${api()}/assets/batch/tags`, {
      asset_ids: assetIds,
      tag_texts: tagTexts,
      remove_tag_ids: removeTagIds,
    })).data
  }

  async function addToProject(projectId: number, assetIds: number[]) {
    return (await axios.post(`${api()}/assets/batch/projects/${projectId}`, {
      asset_ids: assetIds,
    })).data
  }

  async function removeFromProject(assetId: number, projectId: number) {
    return (await axios.delete(`${api()}/assets/item/${assetId}/projects/${projectId}`)).data
  }

  async function getProjects(assetId: number) {
    return (await axios.get(`${api()}/assets/item/${assetId}/projects`)).data
  }

  async function getCollections(assetId: number) {
    return (await axios.get(`${api()}/assets/item/${assetId}/collections`)).data
  }

  async function getContainers(assetId: number) {
    return (await axios.get(`${api()}/assets/item/${assetId}/containers`)).data
  }

  async function promoteContainerMembers(assetId: number) {
    return (await axios.post(`${api()}/assets/item/${assetId}/container-members/promote`)).data
  }

  /** Take one member out of a set or grid; its Asset stays in the library. */
  async function removeContainerMember(assetId: number, memberId: number, expectedRevisionId: number | null = null) {
    return (await axios.post(`${api()}/assets/item/${assetId}/container-members/${memberId}/remove`, { expected_revision_id: expectedRevisionId })).data
  }

  /** Undo a member removal: bring back the Revision it replaced. */
  async function revertContainerMembers(assetId: number, revisionId: number, expectedRevisionId: number) {
    return (await axios.post(`${api()}/assets/item/${assetId}/container-members/revert`, { revision_id: revisionId, expected_revision_id: expectedRevisionId })).data
  }

  async function trash(assetId: number) {
    return (await axios.delete(`${api()}/assets/${assetId}`)).data
  }

  // `profileId` pins the request to one profile even if the window switches
  // while it is being prepared.
  async function trashMany(assetIds: number[], options: AxiosRequestConfig & { profileId?: string } = {}) {
    return (await axios.post(`${api()}/assets/batch/trash`, { asset_ids: assetIds }, options)).data
  }

  async function restore(assetId: number) {
    return (await axios.post(`${api()}/assets/${assetId}/restore`)).data
  }

  async function restoreMany(assetIds: number[]) {
    return (await axios.post(`${api()}/assets/batch/restore`, { asset_ids: assetIds })).data
  }

  async function permanentlyDelete(assetId: number) {
    return (await axios.delete(`${api()}/assets/${assetId}/permanent`)).data
  }

  async function permanentlyDeleteMany(assetIds: number[], options: AxiosRequestConfig & { profileId?: string } = {}) {
    const uniqueAssetIds = [...new Set(assetIds)]

    // Submit the selection in one request; the global deletion queue reports
    // progress in Asset units regardless of how deletion was triggered.
    return (await axios.post(`${api()}/assets/batch/permanent`, {
      asset_ids: uniqueAssetIds,
    }, options)).data
  }

  async function getTrashSourceFileCount(): Promise<{ count: number }> {
    return (await axios.get(`${api()}/trash/source-file-count`)).data
  }

  async function emptyTrash() {
    // Queue the whole Trash in one request rather than one request per Asset.
    const result = (await axios.delete(`${api()}/assets`)).data

    return {
      ...result,
      asset_ids: result.asset_ids || [],
    }
  }

  async function addToCollection(collectionId: number, assetIds: number[], sectionId: number | null = null) {
    return (await axios.post(`${api()}/collections/${collectionId}/items`, {
      asset_ids: assetIds,
      section_id: sectionId,
    })).data
  }

  async function removeFromCollectionSection(sectionId: number, assetId: number) {
    return (await axios.delete(`${api()}/collections/sections/${sectionId}/asset-items/${assetId}`)).data
  }

  async function bulkRemoveFromCollection(collectionId: number, assetIds: number[]) {
    return (await axios.post(`${api()}/collections/${collectionId}/items/bulk-remove`, {
      asset_ids: assetIds,
    })).data
  }

  async function moveCollectionItem(
    collectionId: number,
    assetId: number,
    fromSectionId: number,
    toSectionId: number,
    targetIndex: number,
  ) {
    return (await axios.post(`${api()}/collections/${collectionId}/asset-items/move`, {
      asset_id: assetId,
      from_section_id: fromSectionId,
      to_section_id: toSectionId,
      target_index: targetIndex,
    })).data
  }

  async function bulkMoveCollectionItems(collectionId: number, assetIds: number[], toSectionId: number) {
    return (await axios.post(`${api()}/collections/${collectionId}/items/bulk-move`, {
      asset_ids: assetIds,
      to_section_id: toSectionId,
    })).data
  }

  return {
    fetchAssets,
    fetchAssetIds,
    getAsset,
    getAssetBrowserItem,
    getRevisions,
    restoreRevision,
    getDeletionPreview,
    getContextualMedia,
    promoteContextualMedia,
    getTags,
    getFilterCounts,
    getAvailableImplicitMarkers,
    findAssetIndex,
    addMarker,
    removeMarker,
    bulkMarker,
    addTags,
    removeTag,
    bulkTags,
    addToProject,
    removeFromProject,
    getProjects,
    getCollections,
    getContainers,
    promoteContainerMembers,
    removeContainerMember,
    revertContainerMembers,
    trash,
    trashMany,
    restore,
    restoreMany,
    permanentlyDelete,
    permanentlyDeleteMany,
    emptyTrash,
    getTrashSourceFileCount,
    addToCollection,
    removeFromCollectionSection,
    bulkRemoveFromCollection,
    moveCollectionItem,
    bulkMoveCollectionItems,
  }
}
