/**
 * Which of these library items are clips to play. Chat references media by id
 * alone in several places (a question's options, a message's attachments), and
 * a clip is played in place where a picture is only shown.
 */
import { ref, watch } from 'vue'
import { useMediaState } from './useMediaState'
import { getMediaType } from '../utils/mediaTypes'

export function usePlayableMedia(ids: () => Array<number | null | undefined>) {
  const { mediaState, loadStateForMedia } = useMediaState()
  /** The lookup has finished, whether or not every item was found. */
  const settled = ref(false)
  watch(() => [...new Set(ids().filter((id): id is number => typeof id === 'number'))].join(), async (key, _old, onCleanup) => {
    settled.value = false
    const wanted = key ? key.split(',').map(Number) : []
    let current = true
    onCleanup(() => { current = false })
    if (wanted.some(id => !mediaState.value[id]?.file_format)) await loadStateForMedia(wanted)
    if (current) settled.value = true
  }, { immediate: true })

  function isType(id: number | null | undefined, type: 'audio' | 'video'): boolean {
    const format = id == null ? null : mediaState.value[id]?.file_format
    return !!format && getMediaType({ file_format: format }) === type
  }
  const isAudioMedia = (id: number | null | undefined) => isType(id, 'audio')
  const isVideoMedia = (id: number | null | undefined) => isType(id, 'video')
  /** Found, and not a clip: a click on it can mean something other than play. */
  const isStillMedia = (id: number | null | undefined) =>
    id != null && !!mediaState.value[id]?.file_format && !isAudioMedia(id) && !isVideoMedia(id)
  return { settled, isAudioMedia, isVideoMedia, isStillMedia }
}
