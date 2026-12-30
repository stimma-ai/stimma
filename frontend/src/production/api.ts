// The video timeline's server routes. JSON calls go through axios, which adds
// the profile and PIN headers; picture URLs carry the profile in the query
// because an <img> cannot send headers.
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { getCurrentProfileId } from '../composables/useProfile'
import { getCachedPin } from '../composables/usePinLock'
import type { Edits, TimelineResult } from './types'
import { normalizeEdits } from './edits'
import type { Speech } from './words'

const base = () => `${getApiBase()}/productions`

export async function fetchTimeline(mediaId: number, edits: Edits, signal?: AbortSignal): Promise<TimelineResult> {
  const { data } = await axios.post(`${base()}/media/${mediaId}/timeline`, { edits }, { signal })
  return data as TimelineResult
}

/** Where a clip that has several shots in it cuts between them, in seconds of the clip. */
export async function fetchCuts(mediaId: number): Promise<number[]> {
  const { data } = await axios.get(`${base()}/media/${mediaId}/cuts`)
  return Array.isArray(data?.cuts) ? data.cuts.map(Number) : []
}

/** How loud each clip's own sound is (LUFS), by media id; null where nothing is heard. */
export async function fetchLoudness(mediaIds: number[]): Promise<Record<string, number | null>> {
  const { data } = await axios.get(`${base()}/loudness`, { params: { media_ids: mediaIds.join(',') } })
  return data?.levels || {}
}

/** The part of a voice from `start` to `end` without its long pauses, as new media; null when it has none. */
export async function tightenVoice(mediaId: number, start: number, end: number): Promise<{ id: number; length: number } | null> {
  const { data } = await axios.post(`${base()}/media/${mediaId}/tighten`, null, { params: { start, end } })
  return data?.media_id == null ? null : { id: Number(data.media_id), length: Number(data.after) }
}

/** The outline of a clip's own sound, 60 values a second, 0..1; null when it has none. */
export async function fetchPeaks(mediaId: number): Promise<Float32Array | null> {
  const { data } = await axios.get(`${base()}/media/${mediaId}/peaks`, { responseType: 'arraybuffer' })
  const bytes = new Uint8Array(data)
  return bytes.length ? Float32Array.from(bytes, v => v / 255) : null
}

/** When the beats of a piece of music are, in seconds of the recording; empty without a steady beat. */
export async function fetchBeats(mediaId: number): Promise<number[]> {
  const { data } = await axios.get(`${base()}/media/${mediaId}/beats`)
  return Array.isArray(data?.beats) ? data.beats.map(Number) : []
}

/** The words of a recording and when each is said; "pending" until the server has listened to it. */
export async function fetchSpeech(mediaId: number): Promise<Speech> {
  const { data } = await axios.get(`${getApiBase()}/media/${mediaId}/speech`)
  const words = ((data?.words || []) as Array<[string, number, number, number, boolean]>).map(([text, start, end, , sure]) => ({ text, start, end, sure }))
  // Words of which no time is sure (a language it does not know) have no place on a timeline.
  const lost = data?.state === 'words' && !words.some(w => w.sure)
  return lost ? { state: 'unclear', words: [] } : { state: data?.state || 'none', words }
}

/** Media made in the same chats as this video's clips, newest first. */
export async function fetchNearby(mediaId: number): Promise<number[]> {
  const { data } = await axios.get(`${base()}/media/${mediaId}/nearby`)
  return Array.isArray(data?.media_ids) ? data.media_ids.map(Number) : []
}

export async function renameVideo(assetId: number, title: string): Promise<void> {
  await axios.put(`${base()}/assets/${assetId}/title`, { title })
}

/** The unsaved changes as they are stored, as seen over one version, and which writing of them that is. */
export async function fetchDraft(assetId: number, mediaId: number): Promise<{ edits: Edits; token: string | null }> {
  try {
    const { data } = await axios.get(`${base()}/assets/${assetId}/draft`, { params: { media_id: mediaId } })
    return { edits: normalizeEdits(data?.edits), token: data?.token ?? null }
  } catch (error: any) {
    if (error?.response?.status === 404) return { edits: normalizeEdits(null), token: null }
    throw error
  }
}

/** Store them; what this writing is called. */
export async function saveDraft(assetId: number, edits: Edits): Promise<string | null> {
  const { data } = await axios.put(`${base()}/assets/${assetId}/draft`, { edits })
  return data?.token ?? null
}

/** Let go of them, while they are still that writing. */
export async function deleteDraft(assetId: number, token: string): Promise<void> {
  await axios.delete(`${base()}/assets/${assetId}/draft`, { params: { token } })
}

export interface SavedVersion { asset_id: number; revision_id: number; media_id: number; revision_number: number }

export async function saveVersion(mediaId: number, body: { edits: Edits; note: string; chat_id: number | string | null; as_new_asset?: boolean; /** The stored draft they are, let go of with the save. */ draft?: string | null }): Promise<SavedVersion> {
  const { data } = await axios.post(`${base()}/media/${mediaId}/revision`, body)
  return data as SavedVersion
}

export async function fetchProgram(mediaId: number): Promise<{ filename: string; source: string }> {
  const { data } = await axios.get(`${base()}/media/${mediaId}/program`)
  return data
}

function pictureParams(extra: Record<string, string> = {}): URLSearchParams {
  const params = new URLSearchParams({ ...extra, profile: getCurrentProfileId() || '' })
  const pin = getCachedPin(getCurrentProfileId())
  if (pin) params.set('pin', pin)
  return params
}

/**
 * A strip of `count` frames of a take side by side, each `height` pixels tall
 * at the take's shape; frame i is the one on screen at (i + 0.5) / count of its length.
 */
export function framesUrl(mediaId: number, count: number, height: number): string {
  return `${base()}/media/${mediaId}/frames?${pictureParams({ count: String(count), height: String(height) })}`
}

/** One frame of a drawn element (words, shapes): a PNG the size of its rect. */
export function frameUrl(key: string): string {
  return `${base()}/frame/${key}.png?${pictureParams()}`
}

export interface FramesStatus { known: boolean; ready?: string[]; next?: number; total?: number; failed?: string[] }

/** Which frames are drawn since the first `since`; tells the server where the playhead is. */
export async function fetchFramesStatus(token: string, t: number, since: number, exact: boolean): Promise<FramesStatus> {
  const { data } = await axios.post(`${base()}/frames/status`, { token, t, since, exact })
  return data as FramesStatus
}

export interface FontInfo { family: string; role: string; role_name: string; weights: [number, number]; italic: boolean }
export interface FontCatalog { fonts: FontInfo[]; looks: { id: string; name: string }[]; gradients: Record<string, string[]>; weights: Record<string, string> }

let catalog: Promise<FontCatalog> | null = null
/** The fonts by role, the looks and the gradients words can have (fetched once). */
export function fetchFontCatalog(): Promise<FontCatalog> {
  catalog ||= axios.get(`${base()}/fonts`).then(r => r.data as FontCatalog).catch((e) => { catalog = null; throw e })
  return catalog
}

/** Each font's name set in itself, one 48-pixel row per font in the catalog's order. */
export function fontNamesUrl(): string {
  return `${base()}/fonts/names.png?${pictureParams()}`
}
