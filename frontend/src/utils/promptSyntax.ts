/**
 * Prompt syntax: what the prompt editor colors, as plain ranges.
 *
 * One tokenizer for every place a prompt is drawn with its syntax: the
 * editor's CodeMirror highlighter (composables/useCodeMirrorPrompt.ts) turns
 * these ranges into marks, and read-only views (the media info panel's
 * "as typed" prompt) turn them into spans with the same colors.
 *
 *   {a|b|c}      a list: one option per image           wildcard
 *   <words>      a slot: Fluent varies it, elsewhere     slot
 *                it is its words
 *   {{name}}     a wildcard or segment                   named-wildcard
 *                (a name that is neither: nothing        unknown-name
 *                fills it, in any mode)
 *   [text]       sent exactly as written                 verbatim
 *                (a speech, music or sound tool: the
 *                model's own tag, so not marked)
 *   <Picture 1>  a model's input reference: never a      reference
 *                slot, sent exactly as written
 *   # a note     a line for the chat model               comment
 *                (plain mode: no model reads it)         comment-unread
 */

// How the prompt will be read: drives what is marked.
// enhance: everything is live. plain (Enhance off or no chat model): # lines
// need a model.
// raw: sent exactly as typed, so nothing is special.
export type PromptSyntaxMode = 'enhance' | 'plain' | 'raw'

export type PromptSyntaxKind =
  | 'wildcard'
  | 'named-wildcard'
  | 'unknown-name'
  | 'slot'
  | 'comment'
  | 'comment-unread'
  | 'verbatim'
  | 'reference'

/** A marked range within one line, in that line's offsets. */
export interface PromptSyntaxRange { from: number; to: number; kind: PromptSyntaxKind }

export interface PromptSyntaxOptions {
  mode?: PromptSyntaxMode
  /** Saved wildcard and segment names, lowercased. Without it no name is marked unknown. */
  known?: ReadonlySet<string>
  /** Brackets are the model's own ([whispering], [Verse]) and are sent as typed, so they aren't marked. */
  modelBrackets?: boolean
}

/**
 * A slot: `<` + 2 to 200 characters + `>` on one line, none of `< > { } [ ] | # =`,
 * not starting with `/` after trimming, containing at least one letter, not a bare
 * math comparison (`x < 5 and y > 2`), and not following a letter, digit, `_` or `<`.
 * Leading/trailing spaces inside `< ... >` are allowed and trimmed; optional `label: words`
 * syntax sets a user label (see `parseSlotInner`). Technical tags (<lora:...>, <https://...>,
 * <mailto:...>, <user@example.com>) and model input references (<Picture 1>) are excluded.
 * Both sides (Python slots.py and here) are tested against slotGrammar.cases.json.
 */
const SLOT_RE = /<([^<>{}[\]|#=\n]{2,200})>/g
const SLOT_GUARD = /[<\p{L}\p{N}_]/u
/** An input reference as models write them: <Picture 1> (MiniMax H3), <image1> (Qwen-Image).
    Same as REFERENCE_RE in slots.py; it takes the slot guard too. */
const REFERENCE_RE = /<(?:picture|image|img|video|audio|frame|mask|ref|reference)[ _-]?\d{1,2}>/gi
/** Technical tags that use `<...>` syntax and must never be treated as slots. */
const TECH_TAG_RE = /<(?:(?:lora|lyco|hypernet|embedding|ti):[^><\n]+|https?:\/\/[^><\n]+|mailto:[^><\n]+|[^><\s\n]+@[^><\s\n]+)>/gi
const BARE_MATH_RE = /^\d+(?:\.\d+)?\s+(?:and|or)\b/i
const SLOT_LABEL_MAX = 28

function isValidSlotInner(inner: string): boolean {
  const trimmed = inner.trim()
  if (trimmed.length < 2 || trimmed.startsWith('/')) return false
  if (!/\p{L}/u.test(trimmed)) return false
  if (BARE_MATH_RE.test(trimmed)) return false
  return true
}

/**
 * Trim `<...>` interior and split an optional `label: words` prefix.
 * When a short prefix (1..28 chars before the first `:`) is followed by >= 2 chars of words
 * (ignoring digit:digit like `10:30` or `16:9`), returns `{ label, words }`.
 * Otherwise returns `{ label: null, words: trimmed }`.
 */
export function parseSlotInner(inner: string): { label: string | null; words: string } {
  const trimmed = inner.trim()
  const colon = trimmed.indexOf(':')
  if (colon > 0 && colon <= SLOT_LABEL_MAX) {
    const prev = trimmed[colon - 1]
    const next = colon + 1 < trimmed.length ? trimmed[colon + 1] : ''
    const digitColon = prev >= '0' && prev <= '9' && next >= '0' && next <= '9'
    if (!digitColon) {
      const label = trimmed.slice(0, colon).trim()
      const rest = trimmed.slice(colon + 1).trim()
      if (label.length > 0 && rest.length >= 2) return { label, words: rest }
    }
  }
  return { label: null, words: trimmed }
}

/** The marked ranges of one line, sorted by start (ranges may nest). */
export function lineSyntaxRanges(text: string, options: PromptSyntaxOptions = {}): PromptSyntaxRange[] {
  const mode = options.mode ?? 'enhance'
  const known = options.known
  if (mode === 'raw') return []
  // Comment lines: # at start of line
  if (/^\s*#/.test(text)) return [{ from: 0, to: text.length, kind: mode === 'plain' ? 'comment-unread' : 'comment' }]

  const out: PromptSyntaxRange[] = []
  const named = findNamedWildcards(text, known, out)
  const lists = findBraceGroups(text, out, named)
  const verbatim = findVerbatim(text, options.modelBrackets ? [] : out)
  const references = findReferences(text, out)
  const techTags = findTechTags(text)
  for (const [from, to] of lineSlots(text, [...named, ...lists, ...verbatim, ...references, ...techTags])) {
    out.push({ from, to, kind: 'slot' })
  }
  return out.sort((a, b) => a.from - b.from)
}

type Span = { from: number; to: number }

function findNamedWildcards(text: string, known: ReadonlySet<string> | undefined, out: PromptSyntaxRange[]) {
  const skip: Span[] = []
  const re = /\{\{([^{}]+)\}\}/g
  let match
  while ((match = re.exec(text)) !== null) {
    const from = match.index
    const to = from + match[0].length
    const unknown = known !== undefined && !known.has(match[1].trim().toLowerCase())
    out.push({ from, to, kind: unknown ? 'unknown-name' : 'named-wildcard' })
    skip.push({ from, to })
  }
  return skip
}

function findTechTags(text: string): Span[] {
  const found: Span[] = []
  const re = new RegExp(TECH_TAG_RE.source, 'gi')
  let match
  while ((match = re.exec(text)) !== null) {
    if (match.index > 0 && SLOT_GUARD.test(text[match.index - 1])) continue
    found.push({ from: match.index, to: match.index + match[0].length })
  }
  return found
}

function lineSlots(line: string, skip: Span[]): [number, number][] {
  const out: [number, number][] = []
  const re = new RegExp(SLOT_RE.source, 'g')
  let match
  while ((match = re.exec(line)) !== null) {
    const from = match.index
    if (from > 0 && SLOT_GUARD.test(line[from - 1])) continue
    if (!isValidSlotInner(match[1])) continue
    if (skip.some(r => from >= r.from && from < r.to)) continue
    out.push([from, from + match[0].length])
  }
  return out
}

/** A slot found in a whole prompt: its span (brackets included), its trimmed words (label
    stripped), optional user-given `label`, and `n`, its 1-based order among the prompt's slots. */
export interface FoundSlot { n: number; from: number; to: number; words: string; label?: string }

/** The slot whose span holds `pos` (from <= pos < to), or null. */
export function slotAt(text: string, pos: number): FoundSlot | null {
  const spans = findSlots(text)
  const i = spans.findIndex(([from, to]) => pos >= from && pos < to)
  if (i < 0) return null
  const [from, to] = spans[i]
  const parsed = parseSlotInner(text.slice(from + 1, to - 1))
  return parsed.label
    ? { n: i + 1, from, to, words: parsed.words, label: parsed.label }
    : { n: i + 1, from, to, words: parsed.words }
}

/**
 * Where brackets would go to make the words in [from, to) a slot, or null when they
 * can't: the range is trimmed of surrounding spaces, must sit on one line that is not a
 * comment, must not touch a list, a {{name}}, a [verbatim] bracket or another slot, and
 * the bracketed words must read as a slot by the grammar (so not inside a word, not one
 * character, none of the reserved characters).
 */
export function slotWrapRange(text: string, from: number, to: number): [number, number] | null {
  if (from > to) [from, to] = [to, from]
  while (from < to && /\s/.test(text[from])) from++
  while (to > from && /\s/.test(text[to - 1])) to--
  if (from >= to || text.slice(from, to).includes('\n')) return null
  const lineStart = text.lastIndexOf('\n', from - 1) + 1
  const lineEndAt = text.indexOf('\n', to)
  const line = text.slice(lineStart, lineEndAt < 0 ? text.length : lineEndAt)
  if (/^\s*#/.test(line)) return null
  const a = from - lineStart
  const b = to - lineStart
  if (lineSyntaxRanges(line).some(r => a < r.to && b > r.from)) return null
  const wrapped = `${line.slice(0, a)}<${line.slice(a, b)}>${line.slice(b)}`
  return findSlots(wrapped).some(([f, t]) => f === a && t === b + 2) ? [from, to] : null
}

/**
 * Of the phrases Suggest offered for this exact text, the ones that can still become a
 * slot as they stand, in order, none overlapping another.
 */
export function usableVaryPhrases<T extends { from: number; to: number; text: string }>(text: string, phrases: readonly T[]): T[] {
  const out: T[] = []
  for (const p of [...phrases].sort((x, y) => x.from - y.from)) {
    if (text.slice(p.from, p.to) !== p.text) continue
    const at = slotWrapRange(text, p.from, p.to)
    if (!at || at[0] !== p.from || at[1] !== p.to) continue
    if (out.some(o => p.from < o.to && p.to > o.from)) continue
    out.push(p)
  }
  return out
}

/** Every slot's span in a whole prompt, brackets included (comment lines skipped). */
export function findSlots(text: string): [number, number][] {
  const out: [number, number][] = []
  let at = 0
  for (const line of text.split('\n')) {
    if (!/^\s*#/.test(line)) {
      const marks: PromptSyntaxRange[] = []
      const named = findNamedWildcards(line, undefined, marks)
      const lists = findBraceGroups(line, marks, named)
      const verbatim = findVerbatim(line, marks)
      const references = findReferences(line, marks)
      const techTags = findTechTags(line)
      for (const [from, to] of lineSlots(line, [...named, ...lists, ...verbatim, ...references, ...techTags])) {
        out.push([at + from, at + to])
      }
    }
    at += line.length + 1
  }
  return out
}

/** The prompt's own `{a|b}` lists, in order, outside comment lines: where each sits (braces
    included) and its options. A list inside a list is part of the outer one. */
export function findLists(text: string): Array<{ from: number; to: number; items: string[] }> {
  const out: Array<{ from: number; to: number; items: string[] }> = []
  let at = 0
  for (const line of text.split('\n')) {
    if (!/^\s*#/.test(line)) {
      const marks: PromptSyntaxRange[] = []
      const named = findNamedWildcards(line, undefined, marks)
      for (const { from, to } of findBraceGroups(line, marks, named)) {
        out.push({ from: at + from, to: at + to, items: listItems(line.slice(from + 1, to - 1)) })
      }
    }
    at += line.length + 1
  }
  return out
}

/** A list's options: its text split at the pipes not inside a nested list. */
function listItems(inner: string): string[] {
  const items: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < inner.length; i++) {
    if (inner[i] === '{') depth++
    else if (inner[i] === '}') depth--
    else if (inner[i] === '|' && depth === 0) { items.push(inner.slice(start, i).trim()); start = i + 1 }
  }
  items.push(inner.slice(start).trim())
  return items
}

function findBraceGroups(text: string, out: PromptSyntaxRange[], skip: Span[]) {
  // Match nested braces containing at least one pipe
  const found: Span[] = []
  let i = 0
  while (i < text.length) {
    // Skip positions inside named wildcard ranges
    if (skip.some(r => i >= r.from && i < r.to)) {
      i++
      continue
    }
    if (text[i] === '{') {
      const start = i
      let depth = 1
      i++
      let hasPipe = false
      while (i < text.length && depth > 0) {
        if (text[i] === '{') depth++
        else if (text[i] === '}') depth--
        else if (text[i] === '|' && depth === 1) hasPipe = true
        i++
      }
      if (depth === 0 && hasPipe) {
        out.push({ from: start, to: i, kind: 'wildcard' })
        found.push({ from: start, to: i })
      }
    } else {
      i++
    }
  }
  return found
}

function findVerbatim(text: string, out: PromptSyntaxRange[]) {
  const found: Span[] = []
  const re = /\[([^\]]+)\]/g
  let match
  while ((match = re.exec(text)) !== null) {
    out.push({ from: match.index, to: match.index + match[0].length, kind: 'verbatim' })
    found.push({ from: match.index, to: match.index + match[0].length })
  }
  return found
}

function findReferences(text: string, out: PromptSyntaxRange[]) {
  const found: Span[] = []
  const re = new RegExp(REFERENCE_RE.source, 'gi')
  let match
  while ((match = re.exec(text)) !== null) {
    if (match.index > 0 && SLOT_GUARD.test(text[match.index - 1])) continue
    out.push({ from: match.index, to: match.index + match[0].length, kind: 'reference' })
    found.push({ from: match.index, to: match.index + match[0].length })
  }
  return found
}

/** A run of text with one look: `kind` is the innermost mark over it, or null. */
export interface PromptSyntaxSpan { text: string; kind: PromptSyntaxKind | null }

/**
 * The whole prompt cut into runs for a read-only view. Where marks nest
 * (`{a|[b]}`), a run takes the innermost one, as the editor draws it.
 */
export function promptSyntaxSpans(text: string, options: PromptSyntaxOptions = {}): PromptSyntaxSpan[] {
  const spans: PromptSyntaxSpan[] = []
  const push = (part: string, kind: PromptSyntaxKind | null) => {
    if (!part) return
    const last = spans[spans.length - 1]
    if (last && last.kind === kind) last.text += part
    else spans.push({ text: part, kind })
  }
  const lines = text.split('\n')
  lines.forEach((line, n) => {
    const ranges = lineSyntaxRanges(line, options)
    const cuts = [...new Set([0, line.length, ...ranges.flatMap(r => [r.from, r.to])])].sort((a, b) => a - b)
    for (let c = 0; c < cuts.length - 1; c++) {
      const from = cuts[c]
      const to = cuts[c + 1]
      let inner: PromptSyntaxRange | null = null
      for (const r of ranges) {
        if (r.from <= from && r.to >= to && (!inner || r.from > inner.from || (r.from === inner.from && r.to < inner.to))) inner = r
      }
      push(line.slice(from, to), inner?.kind ?? null)
    }
    if (n < lines.length - 1) push('\n', null)
  })
  return spans
}

/**
 * The editor's syntax colors as Tailwind classes, for read-only views. Keep in
 * step with the `.cm-*` rules in useCodeMirrorPrompt.ts's theme.
 */
export const PROMPT_SYNTAX_CLASS: Record<PromptSyntaxKind, string> = {
  'wildcard': 'text-green-600 bg-green-500/10 rounded-[2px] px-px',
  'named-wildcard': 'text-amber-600 bg-amber-500/10 rounded-[2px] px-px',
  'unknown-name': 'text-red-500 underline decoration-wavy decoration-red-500/80 underline-offset-[3px]',
  'slot': 'text-selection bg-selection/10 rounded-[3px] shadow-[0_0_0_1px_rgb(var(--color-selection-rgb)/0.25)]',
  'comment': 'text-gray-500 italic',
  'comment-unread': 'text-gray-500 italic',
  'verbatim': 'text-blue-500 bg-blue-500/10 rounded-[2px] px-px',
  'reference': 'text-cyan-600 font-semibold bg-cyan-500/10 rounded-[2px] px-px',
}
