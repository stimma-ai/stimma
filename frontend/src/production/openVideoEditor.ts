// "Edit" on a video, from anywhere it is shown: the chat it was made in, with
// the video open in its side panel, in the editor. When that chat is gone a new
// one opens. It joins the chat lists once something
// is done there; until then it is only a way of looking. From inside a chat,
// that chat's own panel shows it.
import { computed, inject, provide, type InjectionKey } from 'vue'
import axios from 'axios'
import router from '../router'
import { getApiBase } from '../apiConfig'
import { setStageIntent } from '../composables/useChatDock'
import { addToast, reportActionError } from '../composables/useToasts'
import { isImage, isVideo } from '../utils/mediaTypes'
import { useWorkingContext } from '../composables/useWorkingContext'
import { useWebSocket } from '../composables/useWebSocket'
import { useWorkspaceTabs } from '../composables/useWorkspaceTabs'
import { sessionFor, sessionKey } from './session'
import { productionsEnabled } from './useExperimentalProductions'

/** A chat's side panel, for a video edited from the slideshow or a menu over that chat; false when it has no room for one. */
export interface VideoEditHost { chatId: () => number | null; show: (assetId: number) => boolean }
const EDIT_HOST: InjectionKey<VideoEditHost> = Symbol('video-edit-host')
/** Loads the media made or shown in the chat, newest first. */
export const CHAT_CLIPS: InjectionKey<() => Promise<any[]>> = Symbol('chat-clips')

/** A chat view offers its own side panel, and its clips, to what is inside it. */
export function provideVideoEditHost(host: VideoEditHost, clips: () => Promise<any[]>) {
  provide(EDIT_HOST, host)
  provide(CHAT_CLIPS, clips)
}
export const useVideoEditHost = () => inject(EDIT_HOST, null)

export const canEditVideos = computed(() => productionsEnabled.value)

/** Clips, with or without pictures among them, can be put together into one video. */
export const canBeOneVideo = (items: any[] | null | undefined) => !!items && items.length > 1
  && items.some(i => isVideo(i)) && items.every(i => isVideo(i) || isImage(i))

let opening = false

const projectId = () => useWorkingContext().activeProjectId.value ?? null
const openInEditor = (assetId: number) => { sessionFor(sessionKey(assetId, 0)).editing = true }

async function run(doing: string, what: string, work: () => Promise<void>) {
  if (opening) return
  opening = true
  // Said only when it takes long enough to wonder.
  const slow = setTimeout(() => addToast(doing, 'info'), 700)
  try { await work() } catch (error: any) {
    const detail = error?.response?.data?.detail
    reportActionError(typeof detail === 'string' ? detail : what, error)
  } finally { clearTimeout(slow); opening = false }
}

// A chat opened only to look leaves nothing behind: its tab goes when it is left unused.
const unused = new Set<string>()
let watching = false
function watchUnused() {
  if (watching) return
  watching = true
  useWebSocket().on('chat_created', (data: any) => { unused.delete(String(data?.chat?.id)) })
  router.afterEach((to, from) => {
    const id = String(from.params.id)
    if (from.name !== 'chat' || !unused.has(id) || (to.name === 'chat' && String(to.params.id) === id)) return
    useWorkspaceTabs().removeTabByEntity('chat', id)
  })
}

async function openChat(mediaId: number) {
  const { data } = await axios.post(`${getApiBase()}/productions/media/${mediaId}/edit`, { project_id: projectId(), find_chat: true })
  openInEditor(Number(data.asset_id))
  if (data.unused) {
    watchUnused()
    unused.add(String(data.chat_id))
  }
  // Its own chat may have shown something else since.
  setStageIntent(Number(data.chat_id), { kind: 'asset', assetId: Number(data.asset_id) })
  await router.push({ name: 'chat', params: { id: data.chat_id } })
}

export function openVideoEditor(mediaId: number | string | null | undefined, host: VideoEditHost | null = null) {
  if (mediaId == null) return
  return run('Opening the editor…', "Couldn't open the video editor.", async () => {
    if (host?.chatId() != null) {
      const { data } = await axios.post(`${getApiBase()}/productions/media/${mediaId}/edit`, { project_id: projectId(), find_chat: false })
      openInEditor(Number(data.asset_id))
      if (host.show(Number(data.asset_id))) return
    }
    await openChat(Number(mediaId))
  })
}

/** The same video again as one of its own, open in the editor; the original stays as it is. */
export function copyVideo(mediaId: number | string | null | undefined, host: VideoEditHost | null = null) {
  if (mediaId == null) return
  return run('Making a copy…', "Couldn't copy the video.", async () => {
    const { data } = await axios.post(`${getApiBase()}/productions/media/${mediaId}/revision`, { as_new_asset: true, note: 'A copy', chat_id: host?.chatId() ?? null })
    openInEditor(Number(data.asset_id))
    if (!host || !host.show(Number(data.asset_id))) await openChat(Number(data.media_id))
  })
}

/** One video from several clips and pictures, in their order, open in the editor. */
export function makeVideoFrom(mediaIds: number[], host: VideoEditHost | null = null) {
  if (!mediaIds.length) return
  return run('Making the video…', "Couldn't make the video.", async () => {
    const { data } = await axios.post(`${getApiBase()}/productions/compose`, { media_ids: mediaIds, project_id: projectId(), chat_id: host?.chatId() ?? null })
    openInEditor(Number(data.asset_id))
    if (!host || !host.show(Number(data.asset_id))) await openChat(Number(data.media_id))
  })
}
