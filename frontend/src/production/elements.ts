// Graphics the editor can add and change: their names in the person's words,
// and where a new one starts out. The server checks every setting
// (backend/productions/elements.py); this only names and places them.
import type { ElementSettings, Timeline, TimelineItem } from './types'
import { manyLabel, wholeTemplate } from './timeline.ts'

export const ELEMENT_NAMES: Record<string, string> = {
  shape: 'Shape', arrow: 'Arrow', callout: 'Callout', lower_third: 'Lower third', icon: 'Icon',
  counter: 'Counter', progress: 'Progress bar', captions: 'Captions', program: 'Drawing',
}

/** A thing the Add menu puts in, with a small picture of it (AddGlyph). */
export interface Addable { id: string; label: string; add: { words: 'title' | 'caption' } | { template: string; first: string; params: Record<string, unknown> } | { type: string; settings: Record<string, unknown> } }
/** Words: by themselves, and set out with others. Each part of a template is changed like any other; `first` is the one picked. */
export const ADD_TEXT: Addable[] = [
  { id: 'text', label: 'Text', add: { words: 'title' } },
  { id: 'caption', label: 'Caption', add: { words: 'caption' } },
  { id: 'title', label: 'Title and subtitle', add: { template: 'title', first: 'title', params: { title: 'Title', subtitle: 'Subtitle' } } },
  { id: 'chapter', label: 'Chapter title', add: { template: 'chapter', first: 'title', params: { number: 1, title: 'Chapter' } } },
  { id: 'lower-third', label: 'Lower third', add: { type: 'lower_third', settings: { name: 'Name', role: 'What they do' } } },
  { id: 'quote', label: 'Quote', add: { template: 'quote', first: 'quote', params: { quote: 'Quote', by: 'Who said it' } } },
  { id: 'end', label: 'End screen', add: { template: 'end', first: 'title', params: { title: 'Thanks for watching', action: 'Subscribe' } } },
]
export const ADD_GRAPHICS: Addable[] = [
  { id: 'arrow', label: 'Arrow', add: { type: 'arrow', settings: { start: [0.32, 0.68], end: [0.55, 0.45], bend: 0.3 } } },
  { id: 'circle', label: 'Circle', add: { type: 'callout', settings: { kind: 'circle', box: [0.42, 0.38, 0.16, 0.24] } } },
  { id: 'highlight', label: 'Highlight', add: { type: 'callout', settings: { kind: 'highlight', box: [0.35, 0.45, 0.3, 0.08] } } },
  { id: 'spotlight', label: 'Spotlight', add: { type: 'callout', settings: { kind: 'spotlight', box: [0.35, 0.3, 0.3, 0.4] } } },
  { id: 'shape', label: 'Shape', add: { type: 'shape', settings: { shape: 'rounded', box: [0.38, 0.38, 0.24, 0.24] } } },
  { id: 'icon', label: 'Icon', add: { type: 'icon', settings: { name: 'check' } } },
  { id: 'counter', label: 'Counter', add: { type: 'counter', settings: { start: 0, end: 100 } } },
  { id: 'progress', label: 'Progress bar', add: { type: 'progress', settings: {} } },
]
/** What each template is called, in the person's words. */
export const TEMPLATE_NAMES: Record<string, string> = { title: 'Title and subtitle', lower_third: 'Lower third', quote: 'Quote', chapter: 'Chapter title', end: 'End screen' }
/** What several picked together are called: a whole template by its name. */
export function severalLabel(doc: Timeline | null | undefined, items: readonly TimelineItem[]): string {
  const whole = wholeTemplate(doc, items)
  return whole ? TEMPLATE_NAMES[whole.name] || 'Template' : manyLabel(items)
}

export const LINE_ENDS = [
  { value: 'none', label: 'None' }, { value: 'arrow-solid', label: 'Arrow' }, { value: 'arrow', label: 'Open arrow' },
  { value: 'circle-solid', label: 'Dot' }, { value: 'circle', label: 'Ring' }, { value: 'square-solid', label: 'Square' },
  { value: 'square', label: 'Open square' }, { value: 'bar', label: 'Bar' },
]
export const SHAPES = [
  { value: 'rect', label: 'Rectangle' }, { value: 'rounded', label: 'Rounded' }, { value: 'ellipse', label: 'Ellipse' },
  { value: 'polygon', label: 'Polygon' }, { value: 'star', label: 'Star' }, { value: 'line', label: 'Line' },
]
export const CALLOUTS = [
  { value: 'circle', label: 'Circle' }, { value: 'highlight', label: 'Highlight' }, { value: 'underline', label: 'Underline' },
  { value: 'bracket', label: 'Brackets' }, { value: 'spotlight', label: 'Spotlight' },
]
export const ICONS = ['check', 'cross', 'arrow', 'play', 'star', 'heart', 'pin', 'bolt', 'plus', 'dot', 'info', 'warning']
export const CAPTION_MODES = [
  { value: 'highlight', label: 'Marker' }, { value: 'color', label: 'Color' }, { value: 'pop', label: 'Bolder' }, { value: 'plain', label: 'None' },
]

/** What a graphic is called: a callout by what it does. */
export const elementName = (el: ElementSettings | null | undefined) =>
  (el?.type === 'callout' && CALLOUTS.find(c => c.value === el.kind)?.label) || ELEMENT_NAMES[el?.type ?? ''] || 'Graphic'

/** Whether the element has words in a text style (and so a font and a look). */
export const isWorded = (el: ElementSettings | null | undefined) => !!el && ['lower_third', 'counter', 'captions'].includes(el.type)
