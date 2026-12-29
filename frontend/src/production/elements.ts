// Graphics the editor can add and change: their names in the person's words,
// and where a new one starts out. The server checks every setting
// (backend/productions/elements.py); this only names and places them.
import type { ElementSettings } from './types'

export const ELEMENT_NAMES: Record<string, string> = {
  shape: 'Shape', arrow: 'Arrow', callout: 'Callout', lower_third: 'Lower third', icon: 'Icon',
  counter: 'Counter', progress: 'Progress bar', captions: 'Captions', program: 'Drawing',
}

/** What the Add menu puts in: a kind of graphic and the settings it starts with. */
export const ADDABLE: Array<{ id: string; label: string; type: string; settings: Record<string, unknown> }> = [
  { id: 'arrow', label: 'Arrow', type: 'arrow', settings: { start: [0.32, 0.68], end: [0.55, 0.45], bend: 0.3 } },
  { id: 'circle', label: 'Circle round something', type: 'callout', settings: { kind: 'circle', box: [0.42, 0.38, 0.16, 0.24] } },
  { id: 'highlight', label: 'Highlight', type: 'callout', settings: { kind: 'highlight', box: [0.35, 0.45, 0.3, 0.08] } },
  { id: 'spotlight', label: 'Spotlight', type: 'callout', settings: { kind: 'spotlight', box: [0.35, 0.3, 0.3, 0.4] } },
  { id: 'lower-third', label: 'Lower third', type: 'lower_third', settings: { name: 'Name', role: 'What they do' } },
  { id: 'shape', label: 'Shape', type: 'shape', settings: { shape: 'rounded', box: [0.38, 0.38, 0.24, 0.24] } },
  { id: 'counter', label: 'Counter', type: 'counter', settings: { start: 0, end: 100 } },
  { id: 'progress', label: 'Progress bar', type: 'progress', settings: {} },
  { id: 'icon', label: 'Icon', type: 'icon', settings: { name: 'check' } },
]

/** Titles made of parts that are each changed like any other: what the Add menu offers, and the part picked first. */
export const TEMPLATES: Array<{ id: string; label: string; first: string; params: Record<string, unknown> }> = [
  { id: 'title', label: 'Opening title', first: 'title', params: { title: 'Title', subtitle: 'Subtitle' } },
  { id: 'quote', label: 'Quote', first: 'quote', params: { quote: 'Quote', by: 'Who said it' } },
  { id: 'chapter', label: 'Chapter title', first: 'title', params: { number: 1, title: 'Chapter' } },
  { id: 'end', label: 'End screen', first: 'title', params: { title: 'Thanks for watching', action: 'Subscribe' } },
]
/** What each template is called, in the person's words (backend/productions/templates.py NAMES). */
export const TEMPLATE_NAMES: Record<string, string> = { title: 'Opening title', lower_third: 'Lower third', quote: 'Quote', chapter: 'Chapter title', end: 'End screen' }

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

/** Whether the element has words in a text style (and so a font and a look). */
export const isWorded = (el: ElementSettings | null | undefined) => !!el && ['lower_third', 'counter', 'captions'].includes(el.type)
