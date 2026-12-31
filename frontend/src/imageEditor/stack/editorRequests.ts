/**
 * Which version an Asset's editor was last asked to edit.
 *
 * An Asset has one editor tab, so the version isn't part of its address: the
 * tab shows the current version unless a specific older one was asked for.
 */
import { shallowRef } from 'vue'

export interface EditorRequest {
  /** The older version to edit; undefined for the current one. */
  revisionId?: string
}

export const editorRequests = shallowRef<ReadonlyMap<string, EditorRequest>>(new Map())

export function requestEditor(assetId: string | number, request: EditorRequest): void {
  editorRequests.value = new Map(editorRequests.value).set(String(assetId), request)
}

export function takeEditorRequest(assetId: string | number): EditorRequest | undefined {
  const request = editorRequests.value.get(String(assetId))
  if (request) {
    const next = new Map(editorRequests.value)
    next.delete(String(assetId))
    editorRequests.value = next
  }
  return request
}
