// What is said in the video: the words of every recording in it, and the beats
// of its music, asked for once each while it is edited. The strip places them,
// and captions are made of them.
import { computed, shallowRef, watch } from 'vue'
import { fetchBeats, fetchSpeech } from './api'
import { isBed, rowsOf } from './timeline'
import type { AudioItem, Timeline, TimelineItem, VisualItem } from './types'
import { hasSound, type Speech } from './words'

export type Voice = AudioItem | VisualItem

export function listenIn(o: { timeline: () => Timeline | null; editing: () => boolean; refresh: () => void }) {
  const rows = computed(() => rowsOf(o.timeline()))
  const speech = shallowRef<Record<number, Speech>>({})
  /** By recording; undefined until they are known, empty for one without a steady beat. */
  const beats = shallowRef<Record<number, number[] | undefined>>({})
  const asked = new Set<number>()
  const askedBeats = new Set<number>()
  const timers = new Set<ReturnType<typeof setTimeout>>()
  let gone = false

  async function ask(id: number, wait = 3000) {
    try {
      const got = await fetchSpeech(id)
      if (gone) return
      speech.value = { ...speech.value, [id]: got }
      if (got.state !== 'pending' && got.state !== 'failed') return
    } catch { if (gone) return }
    // Not listened to yet, or to be tried again: it is asked for again now and then, less and less often.
    const timer = setTimeout(() => {
      timers.delete(timer)
      // Only watched by now, it is asked for when it is edited again.
      if (o.editing()) void ask(id, Math.min(wait * 1.6, 60_000))
      else asked.delete(id)
    }, wait)
    timers.add(timer)
  }
  const sounding = computed(() => ([...rows.value.main, ...rows.value.audio] as TimelineItem[]).filter(hasSound))
  /** A picture on top is silent unless its sound was turned on. */
  const onTop = computed(() => (rows.value.overlay as TimelineItem[]).filter(hasSound).filter(it => !it.mute))
  watch(() => [o.editing(), [...sounding.value, ...onTop.value].map(i => i.media_id).join()] as const, ([editing]) => {
    if (!editing) return
    for (const it of [...sounding.value, ...onTop.value]) {
      const id = it.media_id
      if (!asked.has(id)) { asked.add(id); void ask(id) }
      if (it.kind !== 'audio' || !isBed(it) || askedBeats.has(id)) continue
      askedBeats.add(id)
      fetchBeats(id).catch(() => [] /* It plays without. */).then(v => { if (!gone) beats.value = { ...beats.value, [id]: v } })
    }
  }, { immediate: true })

  // The video was laid out without knowing what is said in these, and it is known by now: its captions come, or go. Once each, whatever comes of it.
  const told = new Set<number>()
  watch(() => (o.timeline()?.unheard || []).filter(id => !['pending', 'failed'].includes(speech.value[id]?.state ?? 'pending') && !told.has(id)), ids => {
    if (!ids.length) return
    ids.forEach(id => told.add(id))
    o.refresh()
  }, { immediate: true })

  /** A long recording with a steady beat is a song. */
  const isSong = (it: Voice) => it.kind === 'audio' && isBed(it) && beats.value[it.media_id]?.length !== 0
  /** Everything in which somebody is heard speaking, as far as it is known. */
  const voices = computed(() => sounding.value.filter(it => {
    const s = speech.value[it.media_id]
    if (it.mute || !s || s.state === 'none' || s.state === 'skipped') return false
    return it.kind !== 'audio' || !isBed(it) || (s.state === 'words' && !isSong(it))
  }))
  /** What captions can be made of: with words in the part of it that plays, or where they may still come. */
  const speakers = computed(() => [...sounding.value, ...onTop.value].filter(it => {
    const s = speech.value[it.media_id]
    if (it.mute || isSong(it)) return false
    return !s || s.state === 'pending' || s.state === 'failed' || (s.state === 'words' && s.words.some(w => w.end > it.src_in && w.start < it.src_out))
  }))

  function stop() {
    gone = true
    timers.forEach(clearTimeout)
  }
  return { speech, beats, voices, speakers, stop }
}
