// The timeline document a video's program returns, and the hand edits layered
// over it. Times are seconds. The player, the strip and the panels read only
// this document; nothing here knows how it was made.

import type { Key } from './motion'

export interface Rect { x: number; y: number; w: number; h: number }

export interface Transition {
  kind: 'cut' | 'dissolve' | 'wipe' | 'dip'
  duration: number
  color?: string
  /** The length asked for, when the transition was shortened to fit. */
  asked?: number | null
}

/** How a picture sits in its area: fit or fill, zoomed up, moved within the slack (-1..1). */
export interface Framing { mode?: 'fit' | 'fill'; zoom?: number; x?: number; y?: number }

/** How a picture is adjusted, each from -1 to 1; 0 is as it is. */
export interface Adjust { brightness?: number; contrast?: number; saturation?: number; warmth?: number }

/** How a shot moves over its picture; `span` is the stretch of it that a piece of a split shot shows. */
export interface Move { kind: 'none' | 'in' | 'out' | 'left' | 'right'; amount?: number; span?: [number, number] }

/** Where a picture on top is: its center and width as fractions of the frame, or the whole frame. */
export type Place = { x: number; y: number; w: number } | { full: true }

export interface Override {
  in_delta?: number | null
  out_delta?: number | null
  dur_delta?: number | null
  crop?: { take: string; rect: Rect } | null
  transition?: Transition | null
  text?: string | null
  gain_db?: number | null
  volume_db?: number | null
  mute?: boolean | null
  /** The take the trims (and freeze) were made on. */
  trim_take?: string | null
  /** Seconds the last frame holds after the clip runs out. */
  freeze?: number | null
  speed?: number | null
  frame?: Framing | null
  adjust?: Adjust | null
  move?: Move | null
  /** Pictures on top: where, how see-through, and seconds it comes and goes later than its shots. */
  place?: Place | null
  opacity?: number | null
  from_delta?: number | null
  to_delta?: number | null
  hidden?: boolean | null
  /** Text: a multiplier on its size. */
  size?: number | null
  /** Text: its center, as fractions of the frame. */
  position?: [number, number] | null
  /** Text: what sets it off from the picture, its color and its font. */
  look?: string | null
  color?: string | null
  font?: string | null
  /** Text drawn as frames: the settings changed by hand, over its look and its program. */
  style?: Partial<TextStyle> | null
  /** Drawn things: their keyframes, replacing the program's. */
  motion?: Motion | null
  /** Graphics: settings changed by hand, over the program's. */
  element?: Record<string, unknown> | null
  /** Text: which side its lines line up on. */
  align?: 'left' | 'center' | 'right' | null
  /** Text: seconds of fade in and out. */
  fade?: number | null
  fade_in?: number | null
  fade_out?: number | null
  /** Sound: dB it goes down by while somebody speaks. */
  duck?: number | null
  /** Sound and text placed in time: seconds later (or earlier). */
  shift?: number | null
  /** A sound added by hand: the shot it goes along with, and how far into it it starts. */
  on?: SoundPlace | null
  /** A slot of its own, for a part that played the same recording as others and was given another. */
  slot?: string | null
}

/** Something the person added: a shot or card behind another, words over a shot, a sound at a time. */
/** Where in a shot a sound starts; with `src`, the moment of the clip (`take`) the shot started at then: it stays with what is seen. */
export interface SoundPlace { shot: string; offset: number; src?: number; take?: string }

export interface AddedItem {
  kind: 'shot' | 'card' | 'layer' | 'text' | 'audio' | 'graphic' | 'template' | 'captions'
  /** Captions: the voice, or the shot somebody talks in, whose words they show. */
  voice?: string
  /** A card made of parts added by hand: which one, and what it says. */
  name?: string
  params?: Record<string, unknown>
  /** A graphic added by hand: which one, and its settings. */
  type?: string
  settings?: Record<string, unknown>
  label?: string
  /** Shots and cards: the item it follows; null puts it first. */
  after?: string | null
  /** The later piece of a shot or sound that was split. */
  piece_of?: string
  /** Such a piece of a sound: the take it was cut from, where that ended then, and where its start would lie. */
  take?: string
  was_out?: number
  anchor?: number
  slot?: string
  src?: [number, number]
  dur?: number
  hold?: boolean
  crop?: Rect
  box?: Rect
  fit?: 'fit' | 'fill'
  volume_db?: number
  mute?: boolean
  color?: string
  text?: string
  style?: string
  over?: string
  /** Words copied from others: the size those were made at, in the program's pixels. */
  size?: number
  /** Words and graphics copied from others: the fade those were given. */
  fade?: number
  /** A picture on top of the whole video, not of one shot. */
  through?: boolean
  at?: number
  gain_db?: number
  fade_in?: number
  fade_out?: number
}

export type OverrideKey = keyof Override

/** The groups of properties a part can have, as the panel and the bar name them. */
export type PanelGroup = 'takes' | 'text' | 'timing' | 'transition' | 'picture' | 'color' | 'sound' | 'words'

export interface Edits {
  overrides: Record<string, Override>
  takes: Record<string, string>
  params: Record<string, unknown>
  /** The main track's order by hand; null takes it back to the program's. */
  order?: string[] | null
  /** What the person added, by item id; null takes a saved one back. */
  added?: Record<string, AddedItem | null>
  /** Media the person put into a slot, by slot. */
  clips?: Record<string, number[] | null>
}

interface ItemBase {
  id: string
  label?: string | null
  track: string
  start: number
  duration: number
  line?: number | null
  edited?: string[]
  /** The person put it there; the program knows nothing of it. */
  added?: boolean
  base?: Record<string, unknown> | null
  ov?: Override | null
  /** One of a template's parts: which template (its id) and what kind it is. */
  template?: TemplateRef | null
  part?: string
}

/** A template that items are parts of: an opening title, a lower third, a quote, a chapter title, an end screen. */
export interface TemplateRef { id: string; name: string }

export interface VisualItem extends ItemBase {
  /** It ends at a time of the video, whatever comes before it. */
  until?: boolean
  kind: 'clip' | 'still'
  slot: string
  take: string
  media_id: number
  media_hash?: string
  src_in: number
  src_out: number
  speed: number
  hold: boolean
  crop?: Rect | null
  box?: Rect | null
  opacity?: number
  media_duration?: number | null
  has_audio?: boolean
  volume_db?: number
  mute?: boolean
  transition?: Transition | null
  out?: Transition | null
  follows?: string | null
  /** Layers: the main-track items it is shown over. */
  over?: string[]
  /** Put on top of the whole video by hand. */
  through?: boolean
  freeze?: number
  frame?: Framing | null
  adjust?: Adjust | null
  move?: Move | null
  /** The rect, in output pixels, the picture is fitted to. */
  area?: Rect | null
  /** The whole picture's rect in output pixels, which may reach past its area. */
  picture?: Rect | null
  /** The part of the source the picture shows before its area crops it. */
  source_crop?: Rect | null
  media_width?: number | null
  media_height?: number | null
}

export interface CardItem extends ItemBase {
  kind: 'card'
  color: string
  transition?: Transition | null
  out?: Transition | null
}

export interface TextItem extends ItemBase {
  kind: 'text'
  text: string
  style?: string
  over?: string[]
  image?: { key: string; width: number; height: number; bbox?: Rect | null } | null
  fade_in?: number
  fade_out?: number
  size?: number
  /** The size in output pixels, after `size`. */
  font_size?: number
  /** Where its words landed; `placed` is where they were put, null for the style's own place. */
  position?: [number, number] | null
  placed?: [number, number] | null
  look?: string
  color?: string
  font?: string
  /** Set when the words are drawn as frames (doodla): its style is `look_style`. */
  draw?: 'doodla'
  look_style?: TextStyle
  frames?: DrawnFrames
  motion?: Motion | null
}

/** How a drawn element moves: keyframes by property ([t, value, ease]; t below zero counts from its end). */
export interface Motion {
  keys: Record<string, Key[]>
  /** How words come out while `reveal` is under 1. */
  by?: 'letters' | 'words' | 'typewriter' | 'wipe'
  /** Each word's own time to come out (words following a voice). */
  times?: number[]
  /** The lists the program wrote itself, over what its ways in and out write. */
  own?: Record<string, Key[]>
  /** The presets the keyframes were written from, as given. */
  enter?: { kind: string; dur: number; from?: string; delay?: number; ease?: string } | null
  exit?: { kind: string; dur: number; from?: string; delay?: number; ease?: string } | null
}

/** A paint: a color, or a gradient through two to five colors. */
export type Paint = string | { colors: string[]; direction: 'horizontal' | 'vertical' | 'diagonal' }

export interface TextEmphasis { words: string; fill?: Paint; highlight?: Paint; weight?: number; italic?: boolean; font?: string }

/** Everything about how words are drawn. Sizes in parts are fractions of the letters' size. */
export interface TextStyle {
  font: string
  weight: number
  italic: boolean
  caps: boolean
  tracking: number
  line_height: number
  wrap: number
  fill: Paint
  stroke: { paint: Paint | 'auto'; width: number; behind: boolean } | null
  shadow: { color: string; opacity: number; blur: number; x: number; y: number } | null
  box: { paint: Paint | 'auto'; opacity: number; padding: number; radius: number; lines: boolean } | null
  glow: { color: string; size: number; strength: number } | null
  long_shadow: { color: string; length: number; angle: number; fade: number } | null
  knockout: boolean
  emphasis: TextEmphasis[]
}

/** The frames of a drawn element: where they go (output pixels) and a key per frame, full size and small. */
export interface DrawnFrames {
  rect: { x: number; y: number; w: number; h: number }
  full: string[]
  low: string[] | null
  /** When each frame starts, in seconds from the item's start. */
  at: number[]
  low_scale: number | null
  /** The compositor moves it (position, scale, rotation, opacity keyframes). */
  moves?: boolean
}

export interface AudioItem extends ItemBase {
  mute?: boolean
  kind: 'audio'
  slot: string
  take: string
  media_id: number
  media_hash?: string
  src_in: number
  src_out: number
  gain_db: number
  fade_in: number
  fade_out: number
  envelope: Array<{ t: number; db: number }>
  media_duration?: number | null
}

/** A drawn graphic: a shape, arrow, callout, lower third, icon, counter, progress bar or captions. */
export interface GraphicItem extends ItemBase {
  kind: 'graphic'
  element: ElementSettings
  /** Captions: what they show the words of. */
  voice?: string
  over?: string[]
  /** Its words' style (lower thirds, counters, captions); its look and size. */
  look_style?: TextStyle
  look?: string
  font_size?: number
  text?: string
  image?: { key: string | null; width: number; height: number; bbox?: Rect | null } | null
  frames?: DrawnFrames
  motion?: Motion | null
  fade_in?: number
  fade_out?: number
  size?: number
  position?: [number, number] | null
  placed?: [number, number] | null
  align?: string
  font?: string
  color?: string
}

export interface ElementSettings { type: string; [setting: string]: any }

export type TimelineItem = VisualItem | CardItem | TextItem | AudioItem | GraphicItem

export interface Track { id: string; kind: 'video' | 'text' | 'audio'; items: TimelineItem[] }

export interface Take {
  id: string
  media_id: number
  media_hash?: string
  label?: string | null
  duration?: number | null
  width?: number | null
  height?: number | null
  fps?: number | null
  has_audio?: boolean
}

export interface Slot { kind: 'clip' | 'still' | 'audio'; chosen: string; takes: Take[] }

export interface ParamOption { value: unknown; label: string }

export interface Param {
  name: string
  kind: 'number' | 'toggle' | 'choice' | 'subset'
  label?: string | null
  default: unknown
  value: unknown
  min?: number
  max?: number
  step?: number
  options?: Array<ParamOption | [unknown, string]>
  line?: number
}

export interface Timeline {
  width: number
  height: number
  fps: number
  background: string
  duration: number
  params: Param[]
  tracks: Track[]
  slots: Record<string, Slot>
  orphans: Array<{ id: string; keys: string[] }>
  warnings?: string[]
  /** Voices (media ids) whose words the video asks for and that were not known when it was laid out. */
  unheard?: number[]
  /** Items removed by hand, in program order. */
  removed?: RemovedItem[]
  order?: { program: string[]; hand: boolean } | null
  /** Seconds it fades to black at its end. */
  end_fade?: number
  /** The size it was made at, before another shape was picked by hand. */
  shape?: [number, number]
  /** The layout rules this video was saved under. */
  rules?: number
  /** An ordinary clip, not put together here yet. */
  plain_clip?: boolean
  /** Names the frames its drawn elements need, to ask how far along they are. */
  frames_token?: string
}

export interface RemovedItem { id: string; label?: string | null; kind: string; media_id?: number | null; line?: number | null; template?: TemplateRef | null }

export type TimelineResult = { ok: true; timeline: Timeline } | { ok: false; error: string; line?: number | null }
