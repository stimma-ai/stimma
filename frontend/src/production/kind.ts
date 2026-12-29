// What an item is, in a word and a glyph, and where a shot stands among the shots.
import type { Component } from 'vue'
import { FilmIcon, MusicalNoteIcon, SparklesIcon, Square3Stack3DIcon, StopIcon } from '@heroicons/vue/24/outline'
import { ELEMENT_NAMES } from './elements'
import TextIcon from './TextIcon.vue'
import { rowsOf } from './timeline'
import type { Timeline, TimelineItem } from './types'

export function kindOf(doc: Timeline | null, i: TimelineItem | null): { name: string; icon: Component } {
  if (!i) return { name: '', icon: FilmIcon }
  if (i.kind === 'text') return { name: 'Text', icon: TextIcon }
  if (i.kind === 'graphic') return { name: ELEMENT_NAMES[i.element?.type] || 'Graphic', icon: SparklesIcon }
  if (i.kind === 'audio') return { name: 'Sound', icon: MusicalNoteIcon }
  if (i.kind === 'card') return { name: 'Color screen', icon: StopIcon }
  const shots = rowsOf(doc).main.filter(m => m.kind !== 'card')
  const at = shots.findIndex(m => m.id === i.id)
  return at < 0 ? { name: 'Picture on top', icon: Square3Stack3DIcon } : { name: i.label === `Shot ${at + 1}` ? `of ${shots.length}` : `Shot ${at + 1} of ${shots.length}`, icon: FilmIcon }
}
