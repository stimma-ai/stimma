// The tabs of the properties panel: the selected part's in one to three, and the whole video's.
import { isLayer } from './timeline.ts'
import type { PanelGroup, TimelineItem } from './types'

export type PanelTab = 'part' | 'look' | 'sound' | 'video'

/** `waiting`: notes and removed parts to be found with the whole video's settings. */
export function tabsFor(it: TimelineItem | null | undefined, waiting = 0): Array<{ value: PanelTab; label: string; count?: number }> {
  const video = { value: 'video' as const, label: 'Video', ...(waiting ? { count: waiting } : {}) }
  if (!it) return [video]
  if (it.kind === 'text') return [{ value: 'part', label: 'Text' }, video]
  if (it.kind === 'graphic') return [{ value: 'part', label: 'Graphic' }, video]
  if (it.kind === 'audio') return [{ value: 'part', label: 'Sound' }, video]
  if (it.kind === 'card') return [{ value: 'part', label: 'Color screen' }, video]
  return [
    { value: 'part', label: isLayer(it) ? 'Place' : 'Shot' },
    { value: 'look', label: 'Picture' },
    ...(it.kind === 'clip' && it.has_audio && !it.hold ? [{ value: 'sound' as const, label: 'Sound' }] : []),
    video,
  ]
}

/** The tab a group of properties is in. */
export function tabOf(it: TimelineItem | null | undefined, group: PanelGroup): PanelTab {
  if (group === 'color') return 'look'
  if (group === 'picture') return isLayer(it) ? 'part' : 'look'
  if (group === 'sound') return it?.kind === 'audio' ? 'part' : 'sound'
  return 'part'
}
